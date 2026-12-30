from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timezone
from email.utils import formatdate, parsedate_to_datetime
import hashlib
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
import uuid

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app import __version__, db, memo
from app.security import auth_enabled, security_middleware
from app.plugins import PLUGINS
from app.services.backup import export_config, import_config
from app.services.health import all_sources_health
from app.services.maintenance import get_settings as get_maintenance_settings
from app.services.maintenance import purge_finished_jobs as purge_finished_jobs_now
from app.services.maintenance import run_cleanup, set_settings as set_maintenance_settings
from app.services.publish_workflow import publish_export_files
from app.services.publish_jobs import start_publish_job, get_publish_job, active_publish_job
from app.services.publisher import test_connection
from app.services.runner import cancel_job as cancel_source_job, run_source, runtime_status
from app.services.diagnostics import (
    build_job_diagnostic_zip,
    build_global_diagnostic_zip,
    render_job_logs_text,
    render_all_job_logs_text,
)
from app.services.exporter import build_unified, refresh_unified_source_state, recover_empty_unified_from_manifests
from app.services.rom_exporter import build_rom_unified
from app.services.state_backup import import_state_backup, post_import_status, state_summary, write_state_backup
from app.services import state_backup as state_backup_service
from app.services import source_runtime
from app.services import download_resolution
from app.services import resolver_advertisement
from app.services import catalog_discovery, client_activity, catalog_audit, media_cache, storefront, self_update, ops_observability
from app.services import discovery_store, discovery_rankings, store_downloads
from app.services.discovery_errors import DiscoveryIndexError, SelectionContextMismatch
from app.services.identity_reindex import cancel_reindex as cancel_identity_reindex, request_reindex as request_identity_reindex, status as identity_reindex_status, startup_reindex_needed, startup_recovery_blocked
from app.services.source_config_migrations import migrate_source_config_defaults
from app.services.identity_diagnostics import build_latest_identity_diagnostic_zip
from app.services.scheduler import (
    next_run,
    normalize_schedule_payload,
    prepare_schedule_runtime,
    run_schedule_now,
    start_scheduler,
    status as scheduler_status,
    stop_scheduler,
)
from app.paths import CODE_ROOT as _CODE_ROOT, state_root
from app.logging_utils import warn as _log_warn

CODE_ROOT = _CODE_ROOT
ROOT = state_root()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    from app.services.link_health import apply_client_resolution_policy
    apply_client_resolution_policy()
    # Make an existing 0.1.162 catalogue immediately usable as a one-URL GameDeck
    # bootstrap after upgrade; no source scan or identity rebuild is required.
    # 0.1.311: a changed catalogue header (resolver/media/store advertisement) is
    # spliced by streaming the whole file (803 + 397 MB). Done synchronously, start-up
    # outlived the deployment health window. The splice keeps its own generation lock
    # and atomic replace; readers keep the previous file meanwhile.
    def _refresh_catalog_headers() -> None:
        try:
            catalog_discovery.refresh_existing_catalogs()
        except Exception as exc:
            _log_warn("startup", "refresh_existing_catalogs failed", exc=exc)
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("GSH_SYNC_CATALOG_HEADERS", "").strip() in {"1", "true"}:
        _refresh_catalog_headers()  # deterministic for tests and explicit opt-in
    else:
        import threading as _threading
        _threading.Thread(target=_refresh_catalog_headers, name="gsh-catalog-headers", daemon=True).start()
    # Upgrade legacy persisted Astral defaults before scheduler/UI/workers consume
    # them. The migration is one-shot, so an explicit future 6 h choice is respected.
    migrate_source_config_defaults("astralgames")
    db.recover_interrupted_jobs()
    # 0.1.394: work files of builds a previous process did not finish (see stale_temp).
    try:
        from app.paths import state_root as _state_root
        from app.services import stale_temp
        _swept = stale_temp.sweep(_state_root() / "data/discovery")
        if _swept["removed"]:
            print(f"[GameSourceHub] {_swept['removed']} fichier(s) de travail orphelin(s) supprimé(s) "
                  f"dans data/discovery ({_swept['freedBytes'] / (1 << 20):.0f} Mio).", flush=True)
    except Exception as exc:
        _log_warn("startup", "stale work files sweep failed", exc=exc)
    if source_runtime.reconcile_interrupted_jobs(db, PLUGINS.keys()):
        try:
            refresh_unified_source_state()
        except Exception as exc:
            _log_warn("startup", "refresh_unified_source_state failed", exc=exc)
    # 0.1.370: with about 120 000 console entries the unified ROM rebuild took 2 min 17 s
    # at start-up (23 November 2026), longer than the deployment health window, and the
    # API did not answer meanwhile. It now runs in the background: ROM discovery answers
    # « index_preparing » (503, retryable) until it is done, as during any rebuild.
    # 0.1.445: the scheduler's first launches wait for it (at most 15 min), so a restart,
    # often the one that follows an out-of-memory kill, does not stack scans on top of it.
    rom_startup_done = threading.Event()

    def _rebuild_rom_unified() -> None:
        try:
            build_rom_unified()
        except Exception as exc:
            _log_warn("startup", "build_rom_unified failed", exc=exc)
        finally:
            rom_startup_done.set()
            # 0.1.379: give the pages freed by this multi-GiB pass back to the system;
            # only the PC rebuild did it, and the idle process kept ~2 GiB.
            try:
                from app.services.memory_cleanup import release_unused_memory
                release_unused_memory()
            except Exception:
                pass
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("GSH_SYNC_ROM_REBUILD", "").strip() in {"1", "true"}:
        _rebuild_rom_unified()
    else:
        import threading as _threading
        _threading.Thread(target=_rebuild_rom_unified, name="gsh-rom-unified", daemon=True).start()

    # v0.1.90 disaster recovery: source archives must never contain runtime data, but
    # v0.1.89 accidentally shipped an empty test unified catalog.  If durable source
    # manifests still contain real releases, reconstruct the library locally first so
    # the UI is usable immediately, then let the normal identity pass refresh metadata
    # in the background.
    recovery = {"recovered": False}
    try:
        recovery = recover_empty_unified_from_manifests()
    except Exception as exc:
        recovery = {"recovered": False, "error": f"{type(exc).__name__}: {exc}"}
    if recovery.get("recovered"):
        try:
            job_id = db.create_job("catalog-recovery", "recovery", origin="startup")
            db.add_log(
                job_id,
                f"🛟 Catalogue restauré depuis l’état durable · mode={recovery.get('mode')} · "
                f"items={int(recovery.get('items') or 0)} · version={__version__}",
            )
            db.finish_job(job_id, "success", recovery)
        except Exception as exc:
            _log_warn("startup", "catalog-recovery job log failed", exc=exc)
        request_identity_reindex(reason="startup_catalog_recovery", force_refresh=False)
    # Do not launch a full Steam/IGDB pass on every container restart. Source scans
    # already rebuild identity automatically; startup work is otherwise reserved for
    # recovery when durable manifests are newer/missing or the normalizer changed.
    elif startup_reindex_needed():
        breaker = startup_recovery_blocked()
        if breaker.get("blocked"):
            print(
                "[GameSourceHub] ⚠️ Reprise identité automatique suspendue après "
                f"{int(breaker.get('consecutive') or 0)} interruption(s) startup_recovery consécutive(s). "
                "Le serveur reste disponible; relance la passe manuellement après correction/diagnostic.",
                flush=True,
            )
        else:
            request_identity_reindex(reason="startup_recovery", force_refresh=False)
    memo.clear_all()
    if not auth_enabled():
        print(
            "[GameSourceHub] ⚠️ Aucune authentification (GSH_AUTH_TOKEN vide) : l'UI/API, y compris "
            "l'export des secrets, est accessible à quiconque atteint ce port. Restreins l'accès "
            "(reverse proxy authentifié, pare-feu) ou définis GSH_AUTH_TOKEN.",
            flush=True,
        )
    from app.services import link_health_automation
    link_health_automation.start()
    start_scheduler(after=rom_startup_done)
    discovery_rankings.start()
    from app.services import system_metadata_updates
    system_metadata_updates.start()
    store_downloads.prewarm_after_publication()
    from app.services import browse_prewarm
    browse_prewarm.start()
    from app.services import rom_arcade_directories
    rom_arcade_directories.start_daily()
    from app.services import memory_cleanup
    memory_cleanup.start_idle_trim()
    try:
        yield
    finally:
        memory_cleanup.stop_idle_trim()
        rom_arcade_directories.stop_daily()
        link_health_automation.stop()
        stop_scheduler()
        discovery_rankings.stop()
        system_metadata_updates.stop()
        store_downloads.stop()


app = FastAPI(title="GameSourceHub", version=__version__, lifespan=lifespan)
from app.link_health_router import router as link_health_router
app.include_router(link_health_router)
templates = Jinja2Templates(directory=str(CODE_ROOT / "app" / "templates"))
app.mount("/static", StaticFiles(directory=str(CODE_ROOT / "app" / "static")), name="static")


@app.middleware("http")
async def _ui_asset_cache_control(request: Request, call_next):
    """Never let an old admin JS bundle survive an application upgrade.

    The UI already uses ?v=<app version>, but v0.1.113 exposed how a missed
    version bump can leave a browser executing stale identity actions. Keep
    critical JS assets explicitly non-cacheable as a second line of defence.
    """
    response = await call_next(request)
    # 0.1.305: an asset URL carrying the exact running version is immutable: the
    # next deployment changes ?v=, so the browser never keeps a stale bundle while
    # skipping ~370 kB of CSS/JS on every console page load.
    if (request.url.path.startswith("/static/") and response.status_code == 200
            and request.query_params.get("v") == __version__):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response
    # Critical admin bundles must never be served stale after an upgrade.
    # Version query (?v=) is the primary bust; this is a second line of defence.
    if request.url.path in {
        "/static/catalog_admin.js",
        "/static/app.js",
        "/static/discovery.js",
        "/static/console_202.js",
        "/static/console_203.js",
        "/static/console_204.js",
        "/static/ops_445.js",
    } or request.url.path.endswith((".js",)) and request.url.path.startswith("/static/console_"):
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


# Authentication (opt-in through GSH_AUTH_TOKEN) and cross-site request rejection run
# before any route or asset. Only the two thin wrappers below sit outside it: the
# identity header (so a 401 also says it comes from GameSourceHub) and the path alias.
app.middleware("http")(security_middleware)


@app.middleware("http")
async def _gsh_identity_header(request: Request, call_next):
    """v0.1.218: a client can tell a GameSourceHub answer from a reverse-proxy answer.

    GameDeck rc441 reported « HTTP 404 » on /api/discovery/capabilities while no Discovery
    request of rc441 appears in the GameSourceHub journal: either something in front of
    GameSourceHub answered, or GameSourceHub answered an unknown path that 0.1.215 did not
    journalise. Both are now visible: the marker (no version) says who answered, and every
    unmatched route requested by GameDeck, or under /api/discovery/, is journalised.
    """
    response = await call_next(request)
    response.headers.setdefault("X-GameSourceHub", "1")
    if response.status_code == 404 and "endpoint" not in request.scope:
        path = request.url.path
        discovery = path.startswith("/api/discovery/")
        try:
            # Path only (never the query string); the activity log is rate-bounded.
            if discovery or client_activity.request_identity(request).get("client") == "gamedeck":
                client_activity.log_request(request, action="discovery" if discovery else "unknown_route",
                    status_code=404, outcome="unknown_route", detail=f"route={path[:160]}")
        except Exception:
            pass
    return response


class _DiscoveryUnderMediaPrefix:
    """v0.1.218: Discovery is also served under /api/media/discovery/.

    Some reverse proxies only forward the /api/media/ prefix that GameDeck already uses
    for artwork; /api/discovery/ then gets the proxy's own 404. The alias is rewritten to
    the real route *before* authentication, so GSH_PUBLIC_DISCOVERY (not the media rule)
    still decides who may read it, and logs show the canonical route.
    """

    PREFIX = "/api/media/discovery/"

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and str(scope.get("path", "")).startswith(self.PREFIX):
            path = "/api/discovery/" + scope["path"][len(self.PREFIX):]
            scope = dict(scope, path=path, raw_path=path.encode("utf-8"))
        try:
            await self.inner(scope, receive, send)
        finally:
            route=getattr(scope.get('route'),'path','')
            if route:scope.setdefault('state',{})['gsh_activity_route']=route


# 0.1.411: names chosen for sources in the console, in the client APIs' answers (inside the
# Discovery alias rewrite, the diagnostics and compression layers).
from app.services.source_names import NamesMiddleware
app.add_middleware(NamesMiddleware)
app.add_middleware(_DiscoveryUnderMediaPrefix)
from app.services.api_diagnostics import ApiDiagnostics
app.add_middleware(ApiDiagnostics)
from app.services.http_compression import GzipTextMiddleware
app.add_middleware(GzipTextMiddleware)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={"version": __version__})


@app.get("/healthz")
def healthz():
    try:
        db.init_db()
        return {
            "ok": True,
            "service": "GameSourceHub",
            "version": app.version,
            "scheduler": scheduler_status(),
            "runner": runtime_status(),
        }
    except Exception as exc:
        return JSONResponse(status_code=503, content={"ok": False, "error": str(exc)})


@app.get("/api/health")
def api_health():
    return healthz()


@app.get("/api/ops/overview")
def ops_overview():
    """Admin-only, bounded operational health; never a public media endpoint."""
    return ops_observability.snapshot()


@app.get("/api/identity-bindings")
def identity_bindings():
    rows = db.list_identity_bindings()
    out = []
    import json as _json
    for row in rows:
        data = dict(row)
        try:
            data["external_ids"] = _json.loads(data.pop("external_ids_json") or "{}")
        except Exception:
            data["external_ids"] = {}
        out.append(data)
    return {"items": out, "count": len(out)}


@app.post("/api/identity-bindings")
def save_identity_binding(payload: dict = Body(...)):
    from app.services.identity import normalized_title, _binding_row_key, canonical_title
    title = str(payload.get("title") or payload.get("canonical_title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Titre requis")
    ids = dict(payload.get("external_ids") or {})
    if payload.get("steam_appid") is not None:
        value = str(payload.get("steam_appid") or "").strip()
        if value:
            if not value.isdigit() or int(value) <= 0:
                raise HTTPException(status_code=400, detail="steam_appid invalide")
            ids["steam_appid"] = value
        else:
            ids.pop("steam_appid", None)
    if payload.get("igdb_id") is not None:
        value = str(payload.get("igdb_id") or "").strip()
        if value:
            if not value.isdigit() or int(value) <= 0:
                raise HTTPException(status_code=400, detail="igdb_id invalide")
            ids["igdb_id"] = value
        else:
            ids.pop("igdb_id", None)

    canonical = canonical_title(title)
    computed_key = _binding_row_key(normalized_title(canonical))
    provided_key = str(payload.get("binding_key") or "").strip()
    if provided_key and provided_key != computed_key:
        # Editing the canonical title changes the lookup key. Leaving the old key in
        # place makes the correction invisible after the next unified rebuild.
        db.delete_identity_binding(provided_key)
        db.delete_identity_review(provided_key)

    db.upsert_identity_binding(computed_key, canonical, ids, confidence=1.0, match_method="manual", locked=True)
    db.upsert_identity_review(computed_key, "approved", note=str(payload.get("note") or "manual override"))
    build_unified()
    return {"ok": True, "binding_key": computed_key, "canonical_title": canonical, "external_ids": ids, "locked": True}


@app.delete("/api/identity-bindings/{binding_key:path}")
def remove_identity_binding(binding_key: str):
    db.delete_identity_binding(binding_key)
    return {"ok": True}


def _identity_provider_state() -> dict:
    import os
    steam_key_db = str(db.get_app_config("identity.steam_web_api_key", "") or "").strip()
    steam_key_env = str(os.getenv("GSH_STEAM_WEB_API_KEY") or "").strip()
    steam_key = steam_key_env or steam_key_db
    client_id_db = str(db.get_app_config("identity.igdb_client_id", "") or "").strip()
    secret_db = str(db.get_app_config("identity.igdb_client_secret", "") or "").strip()
    client_id_env = str(os.getenv("GSH_IGDB_CLIENT_ID") or "").strip()
    secret_env = str(os.getenv("GSH_IGDB_CLIENT_SECRET") or "").strip()
    client_id = client_id_env or client_id_db
    secret = secret_env or secret_db
    try:
        from app.services.identity import _LOOKUP_NORMALIZER_VERSION
        normalizer_version = int(_LOOKUP_NORMALIZER_VERSION)
    except Exception:
        normalizer_version = 0
    return {
        "runtime": {"version": __version__, "normalizer_version": normalizer_version},
        "steam": {
            "enabled": True,
            "credentials_required": False,
            "mode": "istoreservice" if steam_key else "legacy_public_fallback",
            "web_api_key_configured": bool(steam_key),
            "web_api_key_from_env": bool(steam_key_env),
            "editable": not bool(steam_key_env),
        },
        "igdb": {
            "configured": bool(client_id and secret),
            "client_id": client_id or "",
            "client_secret_configured": bool(secret),
            "client_id_from_env": bool(client_id_env),
            "client_secret_from_env": bool(secret_env),
            "editable": not bool(client_id_env or secret_env),
        },
        "reindex": identity_reindex_status(),
    }


@app.get("/api/identity/providers")
def identity_providers():
    return _identity_provider_state()


@app.post("/api/identity/providers/steam")
def identity_provider_steam_save(payload: dict = Body(...)):
    import os
    env_key = str(os.getenv("GSH_STEAM_WEB_API_KEY") or "").strip()
    if env_key:
        raise HTTPException(409, "La clé Steam Web API est fournie par GSH_STEAM_WEB_API_KEY")
    incoming = str(payload.get("web_api_key") or "").strip()
    if not incoming or incoming in ("••••••••", "********"):
        raise HTTPException(400, "Clé Steam Web API requise")
    db.set_app_config("identity.steam_web_api_key", incoming)
    from app.services.identity import invalidate_steam_identity_cache
    invalidate_steam_identity_cache()
    # Refresh Valve's catalogue only. IGDB title/metadata answers are independent of
    # the Steam key and can safely stay cached; replaying them made a simple key save
    # trigger 30-100 minute reindexes on 30k-title catalogues.
    reindex = request_identity_reindex(reason="steam_api_key_saved", force_refresh=False)
    return {"ok": True, "reindex_requested": reindex, **_identity_provider_state()}


def _short_reason(exc: BaseException) -> str:
    """0.1.454: a short reason for the console, without the exception class or any address
    (the class goes to the server log)."""
    import re
    from app.net import request_failure_info
    info = request_failure_info(exc) or {}
    reason = {"upstream_timeout": "délai dépassé", "dns_resolution_failed": "adresse introuvable",
              "upstream_connection_failed": "connexion impossible"}.get(str(info.get("reason") or ""))
    if reason:
        return reason
    text = re.sub(r"https?://\S+", "", str(exc)).strip().splitlines()
    text = re.sub(r"\s+", " ", text[0] if text else "").strip(" :;,.")
    return (text[:160] + "…" if len(text) > 160 else text) or "erreur réseau"


@app.post("/api/identity/providers/steam/test")
def identity_provider_steam_test():
    import requests
    from app.services.identity import _steam_web_api_key, _STEAM_STORE_APPS_URL
    key = _steam_web_api_key()
    if not key:
        raise HTTPException(400, "Configure d'abord une clé Steam Web API")
    try:
        r = requests.get(
            _STEAM_STORE_APPS_URL,
            params={"key": key, "input_json": __import__("json").dumps({"max_results": 1, "include_games": True, "include_dlc": False}, separators=(",", ":"))},
            timeout=(8, 20), headers={"User-Agent": f"GameSourceHub/{__version__}"},
        )
        if r.status_code >= 400:
            raise HTTPException(400, f"Steam refuse la requête HTTP {r.status_code}")
        payload = r.json() or {}
        apps = list(((payload.get("response") or {}).get("apps") or []))
        if not apps:
            raise HTTPException(400, "Steam répond, mais sans le jeu de test : vérifie la clé")
        sample = str(apps[0].get("name") or "")
    except HTTPException:
        raise
    except Exception as exc:
        _log_warn("identity", "test Steam sans réponse", exc=exc)
        raise HTTPException(503, f"Steam ne répond pas : {_short_reason(exc)}")
    # A provider test must stay a cheap connectivity check. Saving credentials or the
    # explicit reindex button is what schedules catalogue work; testing used to queue
    # a second full pass immediately after save.
    return {"ok": True, "sample": sample,
            "message": f"Steam IStoreService valide{(' · ' + sample) if sample else ''}"}


@app.delete("/api/identity/providers/steam")
def identity_provider_steam_clear():
    import os
    if os.getenv("GSH_STEAM_WEB_API_KEY"):
        raise HTTPException(409, "La clé Steam Web API est fournie par l'environnement")
    db.set_app_config("identity.steam_web_api_key", "")
    return {"ok": True, **_identity_provider_state()}


@app.post("/api/identity/providers/igdb")
def identity_provider_igdb_save(payload: dict = Body(...)):
    import os
    # Each environment variable is authoritative independently. This still allows,
    # for example, a Docker-provided Client ID with a secret entered in the UI.
    env_client_id = str(os.getenv("GSH_IGDB_CLIENT_ID") or "").strip()
    env_secret = str(os.getenv("GSH_IGDB_CLIENT_SECRET") or "").strip()
    stored_client_id = str(db.get_app_config("identity.igdb_client_id", "") or "").strip()
    stored_secret = str(db.get_app_config("identity.igdb_client_secret", "") or "").strip()
    incoming_client_id = str(payload.get("client_id") or "").strip()
    incoming_secret = str(payload.get("client_secret") or "").strip()
    effective_client_id = env_client_id or incoming_client_id or stored_client_id
    effective_secret = env_secret or (stored_secret if incoming_secret in ("", "••••••••", "********") else incoming_secret)
    if not effective_client_id:
        raise HTTPException(400, "Client ID IGDB requis")
    if not effective_secret:
        raise HTTPException(400, "Client Secret IGDB requis")
    if not env_client_id:
        db.set_app_config("identity.igdb_client_id", effective_client_id)
    if not env_secret:
        db.set_app_config("identity.igdb_client_secret", effective_secret)
    try:
        from app.services import identity as _identity
        _identity._IGDB_TOKEN["token"] = None
        _identity._IGDB_TOKEN["expires_at"] = 0.0
    except Exception:
        pass
    # Provider credentials changed, not the IGDB catalogue itself. Reuse positive and
    # fresh negative caches while still re-running unresolved titles automatically.
    reindex = request_identity_reindex(reason="igdb_credentials_saved", force_refresh=False)
    return {"ok": True, "reindex_requested": reindex, **_identity_provider_state()}


@app.post("/api/identity/providers/igdb/test")
def identity_provider_igdb_test():
    from app.services.identity import (
        _igdb_credentials, _igdb_access_token, _igdb_exact_title_bindings, _igdb_game_metadata,
    )
    client_id, secret = _igdb_credentials()
    if not client_id or not secret:
        raise HTTPException(400, "Configure d'abord le Client ID et le Client Secret IGDB")
    token = _igdb_access_token(client_id, secret)
    if not token:
        raise HTTPException(400, "Authentification Twitch refusée. Vérifie le Client ID et le Client Secret")

    # Exercise the real title-search path, but do not turn a single provider-search
    # oddity into a false red credential test. Portal 2 is also known deterministically
    # as IGDB 72 and Steam 620; the production binder can resolve it through the
    # Steam→IGDB crosswalk even when IGDB's free-text search temporarily returns no row.
    try:
        probe, probe_stats = _igdb_exact_title_bindings(["Portal 2"], force_refresh=True)
        probe_id = str(probe.get("portal 2") or "")
        compact = {k: v for k, v in probe_stats.items() if not str(k).startswith("_")}
        title_search_ok = bool(probe_id)

        direct_meta, direct_stats = _igdb_game_metadata(["72"], force_refresh=True)
        direct_row = direct_meta.get("72") if isinstance(direct_meta, dict) else None
        direct_name = str((direct_row or {}).get("name") or "").strip()
        direct_ok = bool(direct_row and direct_name.casefold() == "portal 2")
        direct_compact = {k: v for k, v in direct_stats.items() if not str(k).startswith("_")}

        if not title_search_ok and direct_ok:
            probe_id = "72"
            return {
                "ok": True, "client_id": client_id, "probe": "Portal 2",
                "probe_igdb_id": probe_id, "probe_stats": compact,
                "direct_probe_stats": direct_compact, "title_search_ok": False,
                "warning": "La recherche texte de contrôle n'a pas renvoyé Portal 2, mais OAuth + accès IGDB direct sont valides. Le binder conserve les crosswalk Steam/IGDB.",
                "message": "OAuth + IGDB valides · Portal 2 → IGDB 72 (contrôle direct; recherche texte momentanément sans résultat)",
            }
        if not title_search_ok and not direct_ok:
            raise HTTPException(400,
                f"OAuth valide mais IGDB ne renvoie ni le match texte ni le contrôle direct Portal 2/IGDB 72. "
                f"Recherche: {compact}; direct: {direct_compact}")
    except HTTPException:
        raise
    except Exception as exc:
        _log_warn("identity", "test IGDB sans réponse", exc=exc)
        raise HTTPException(503, f"IGDB ne répond pas : {_short_reason(exc)}")

    return {
        "ok": True, "client_id": client_id, "probe": "Portal 2", "probe_igdb_id": probe_id,
        "probe_stats": compact, "direct_probe_stats": direct_compact, "title_search_ok": True,
        "message": f"OAuth + recherche IGDB réelles valides · Portal 2 → IGDB {probe_id}",
    }


@app.delete("/api/identity/providers/igdb")
def identity_provider_igdb_clear():
    import os
    if os.getenv("GSH_IGDB_CLIENT_ID") or os.getenv("GSH_IGDB_CLIENT_SECRET"):
        raise HTTPException(409, "Les identifiants IGDB sont fournis par l'environnement")
    db.set_app_config("identity.igdb_client_id", "")
    db.set_app_config("identity.igdb_client_secret", "")
    try:
        from app.services import identity as _identity
        _identity._IGDB_TOKEN["token"] = None
        _identity._IGDB_TOKEN["expires_at"] = 0.0
    except Exception:
        pass
    return {"ok": True, **_identity_provider_state()}



@app.get("/api/identity/reindex-status")
def identity_reindex_status_api():
    return identity_reindex_status()


@app.get("/api/identity/diagnostics/latest")
def identity_diagnostics_latest():
    try:
        path = build_latest_identity_diagnostic_zip()
        return FileResponse(path, media_type="application/zip", filename=path.name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Export diagnostic identité impossible: {exc}")


@app.post("/api/identity/reindex")
def identity_reindex_start(payload: dict = Body(default={})):  # explicit manual/force pass
    return request_identity_reindex(reason=str(payload.get("reason") or "manual"), force_refresh=bool(payload.get("force_refresh", False)))


@app.get("/api/identity-review")
def identity_review(q: str = "", status: str = "", limit: int = 200, offset: int = 0):
    from app.services.identity_review import review_catalog
    return review_catalog(q=q, status=status, limit=max(1, min(int(limit or 200), 1000)), offset=max(0, int(offset or 0)))


@app.get("/api/identity-review/candidates/steam")
def identity_review_steam_candidates(q: str, limit: int = 20):
    from app.services.identity_review import steam_candidates
    return {"items": steam_candidates(q, limit=max(1, min(int(limit or 20), 100)))}


@app.get("/api/identity-review/gate")
def identity_review_gate():
    from app.services.identity_review import publication_gate
    return publication_gate()


@app.get("/api/identity-review/policy")
def identity_review_policy():
    from app.services.identity_review import policy
    return policy()


@app.post("/api/identity-review/policy")
def identity_review_policy_save(payload: dict = Body(...)):
    from app.services.identity_review import save_policy
    return save_policy(payload)


@app.post("/api/identity-review/rebuild")
def identity_review_rebuild(payload: dict | None = Body(default=None)):
    # Keep the generic rebuild incremental unless an explicit force is requested.
    payload = payload if isinstance(payload, dict) else {}
    return request_identity_reindex(
        reason="manual_review_rebuild",
        force_refresh=bool(payload.get("force_refresh", False)),
    )


@app.post("/api/identity-review/retry-unmatched")
def identity_review_retry_unmatched():
    # Dedicated contract for the UI button: this must *always* bypass negative /
    # ambiguous provider cache rows. Positive IGDB evidence is still preserved by
    # Identity v36 selective-refresh semantics. No client payload can accidentally
    # downgrade this to a cache-only pass.
    return request_identity_reindex(
        reason="manual_retry_unmatched",
        force_refresh=True,
    )


@app.post("/api/identity-review/retry-review")
def identity_review_retry_review():
    # v0.1.132: review rows deserve the same fresh-provider pass as unmatched rows.
    # The reindex remains global so exact bindings can propagate safely across sibling
    # releases, but the dedicated reason keeps diagnostics/audit trails explicit.
    return request_identity_reindex(
        reason="manual_retry_review",
        force_refresh=True,
    )


@app.post("/api/identity-review/{binding_key:path}")
def identity_review_update(binding_key: str, payload: dict = Body(...)):
    from app.services.identity_review import set_review
    try:
        return set_review(binding_key, str(payload.get("status") or ""), str(payload.get("note") or ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/source-health")
def source_health():
    return all_sources_health()


@app.get("/api/download-resolver/capabilities")
def download_resolver_capabilities(request: Request):
    started = time.perf_counter()
    result = download_resolution.capabilities()
    client_activity.log_request(
        request, action="capabilities", status_code=200,
        duration_ms=round((time.perf_counter() - started) * 1000), outcome="ok",
    )
    return result


def _storefront_response(request: Request, payload: dict):
    """Cache small, versioned, read-only storefront JSON with conditional GETs."""
    import json
    # 0.1.303: ``ageSeconds`` follows the request clock, so hashing it gave every
    # response a new ETag and If-None-Match never matched. The validator covers
    # the catalogue content; ages remain relative to the response Date.
    basis = {k: ({kk: vv for kk, vv in v.items() if kk != "ageSeconds"} if isinstance(v, dict) else v)
             for k, v in payload.items() if k != "ageSeconds"}
    # 0.1.445: the body is serialised only when it is sent; a 304 needs the validator alone.
    def body() -> bytes:
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    same = basis == payload
    wire = body() if same else None
    etag_wire = wire if same else json.dumps(basis, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    etag = '"' + hashlib.sha256(etag_wire).hexdigest()[:32] + '"'
    cache_scope = "public" if os.getenv("GSH_PUBLIC_DISCOVERY", "").strip().lower() in {"1", "true", "yes", "on"} else "private"
    headers = {"ETag": etag, "Cache-Control": f"{cache_scope}, max-age=30, stale-while-revalidate=120",
               "Vary": "Authorization", "X-GSH-Discovery-Schema": payload.get("schema", rom_discovery._SCHEMA if request.url.path.startswith("/api/rom-discovery/") else storefront.SCHEMA)}
    if request.url.path.startswith('/api/launchers/v1/'):
        headers['Cache-Control']='private, max-age=30, must-revalidate'
    if request.url.path.startswith('/api/rom-discovery/') or request.url.path in ('/api/discovery/bootstrap','/api/discovery/capabilities','/api/discovery/revision'):
        headers['Cache-Control']=cache_scope+', no-cache, must-revalidate'
    from email.utils import formatdate
    try:
        snapshot = rom_discovery._path() if request.url.path.startswith('/api/rom-discovery/') else storefront._path()
        if request.url.path.startswith('/api/launchers/v1/'):
            from app.services import launchers
            snapshot=Path(launchers.__file__).with_name('launcher_registry_v1.json')
        headers['Last-Modified'] = formatdate(snapshot.stat().st_mtime, usegmt=True)
    except OSError:
        pass
    validators = {v.strip().removeprefix('W/') for v in request.headers.get("if-none-match", "").split(",")}
    if etag in validators or '*' in validators:
        return Response(status_code=304, headers=headers)
    return Response(content=wire if wire is not None else body(), media_type="application/json", headers=headers)


# One user rapidly scrolling the storefront should not let a burst of anonymous
# requests consume the entire shared FastAPI thread pool during first index warmup.
_DISCOVERY_SLOTS = threading.BoundedSemaphore(8)
_STORE_DOWNLOAD_SLOTS = threading.BoundedSemaphore(2)
# 0.1.394: a third simultaneous read waits up to 0.4 s for one of the two slots instead of
# being refused at once. A read takes about 13 ms; GameDeck received nine 429 in 24 hours
# (28 November 2026) and each one cost it a 2 s retry. A busy index still answers 429.
_STORE_DOWNLOAD_WAIT = 0.4


def _store_download_slot() -> bool:
    return _STORE_DOWNLOAD_SLOTS.acquire(timeout=_STORE_DOWNLOAD_WAIT)


# v0.1.218: only these routes look a game up; a KeyError elsewhere is a server bug
# (503, logged), never a misleading « 404 jeu absent » on /capabilities or /home.
_DISCOVERY_GAME_LOOKUPS = {"detail", "similar", "releases"}


def _discovery_failed(request: Request, started: float, status: int, outcome: str, detail: str, code: str = '') -> HTTPException:
    # v0.1.218: failures were never journalised, so a GameDeck « HTTP 404 » could not be
    # told apart from a reverse-proxy 404 that never reached GameSourceHub.
    trace=(request.scope.get('state', {}).get('gsh_trace_id') or uuid.uuid4().hex) if status in (429,503) else None
    try:
        client_activity.log_request(request, action="discovery", status_code=status,
            duration_ms=round((time.perf_counter() - started) * 1000), outcome=outcome,
            detail=f"route={request.url.path}"+(f" trace_id={trace}" if trace else ""))
    except Exception:
        pass
    headers={"Cache-Control":"no-store"}
    if trace:headers.update({"Retry-After":"2","X-GSH-Trace-Id":trace,"X-GSH-Error-Code":code or ("discovery_busy" if status==429 else "discovery_index_unavailable"),"X-GSH-Retryable":"true"})
    return HTTPException(status,detail,headers=headers)


def _discovery_read(request: Request, fn, **kwargs):
    started = time.perf_counter()
    scope_token=None
    if not _DISCOVERY_SLOTS.acquire(blocking=False):
        raise _discovery_failed(request, started, 429, "busy", "Trop de requêtes de découverte simultanées")
    try:
        pc_read=request.url.path.startswith('/api/discovery/')
        from app.services import execution_context
        domain=request.query_params.get('client_domain','') if pc_read else ''
        scope_token=execution_context.select_scope(domain)
        rom_read=request.url.path.startswith('/api/rom-discovery/')
        before=storefront.snapshot_info() if pc_read else None
        payload = fn(**kwargs)
        after=storefront.snapshot_info() if pc_read else None
        if before and after and before['catalogRevision']!=after['catalogRevision']:
            payload=fn(**kwargs)
            final=storefront.snapshot_info()
            if not final or final['catalogRevision']!=after['catalogRevision']:
                raise RuntimeError('discovery_snapshot_changed')
            after=final
        if after: payload.update(after)
        if pc_read:payload['clientDomain']=domain or 'all'
        if rom_read:
            current=rom_discovery.revision()
            # 0.1.378: an unpinned browse read keeps the complete previous snapshot during a
            # rebuild (marked stale), like the PC catalogue; pinned selections and downloads
            # still get the retryable 503 through check_catalog_revision.
            if payload.get('catalogRevision')!=current.get('catalogRevision'):
                payload=fn(**kwargs)
                final=rom_discovery.revision()
                if final.get('stale') or payload.get('catalogRevision')!=final.get('catalogRevision'):
                    raise RuntimeError('rom_snapshot_changed')
    except SelectionContextMismatch as exc:
        return JSONResponse({'code': exc.code, 'detail': 'Le catalogue a changé ; recharge la sélection vérifiée.',
            'retryable': False, 'refreshRequired': True}, status_code=409,
            headers={'Cache-Control': 'private, no-store', 'Vary': 'Authorization'})
    except DiscoveryIndexError as exc:
        raise _discovery_failed(request, started, 503, "unavailable", "Index de découverte invalide ; republie le catalogue") from exc
    except ValueError as exc:
        raise _discovery_failed(request, started, 400, "invalid", str(exc)) from exc
    except KeyError as exc:
        if getattr(fn, "__name__", "") in _DISCOVERY_GAME_LOOKUPS:
            raise _discovery_failed(request, started, 404, "not_found", "Jeu absent de la découverte") from exc
        raise _discovery_failed(request, started, 503, "error", "Index de découverte indisponible; republie le catalogue") from exc
    except (FileNotFoundError, OSError) as exc:
        raise _discovery_failed(request, started, 503, "unavailable", "Découverte indisponible ; vérifie l'index du catalogue") from exc
    except RuntimeError as exc:
        if str(exc) in {'rom_index_preparing','rom_snapshot_changed','discovery_snapshot_changed','catalog_index_preparing','discovery_index_preparing'}:
            code='index_preparing' if str(exc) in {'catalog_index_preparing','discovery_index_preparing'} else 'rom_index_preparing' if str(exc).startswith('rom_') else 'discovery_snapshot_changed'
            failure=_discovery_failed(request,started,503,'rebuilding','Catalogue en cours de reconstruction ; réessaie dans quelques secondes.',code)
            body={'detail':failure.detail,'code':code,'retryable':True,'retryAfter':2,'traceId':failure.headers['X-GSH-Trace-Id']}
            headers=dict(failure.headers)
            if code=='index_preparing':
                # 0.1.436 (GameDeck GD-GSH-INDEX-503-20261203): a fixed 2 s for 25 minutes was
                # not honest; the delay comes from the build or store rebuild actually running.
                try:
                    from app.services.preparation_estimate import snapshot_wait
                    wait=snapshot_wait()
                    body.update(retryAfter=wait['seconds'],retry_after=wait['seconds'],
                                preparation={'cause':wait['cause'],'basis':wait['basis'],'estimate':True})
                    headers['Retry-After']=str(wait['seconds'])
                except Exception:
                    pass
            return JSONResponse(body,status_code=503,headers=headers)
        raise _discovery_failed(request,started,503,'error','Index de découverte indisponible; republie le catalogue') from exc
    except Exception as exc:
        # Do not expose internal paths/SQLite SQL to unauthenticated consumers.
        raise _discovery_failed(request, started, 503, "error", "Index de découverte indisponible; republie le catalogue") from exc
    finally:
        if scope_token is not None:execution_context.reset_scope(scope_token)
        _DISCOVERY_SLOTS.release()
    if request.url.path.startswith('/api/discovery/games/') and request.url.path.endswith('/releases'):
        result = JSONResponse(payload, headers={'Cache-Control': 'private, no-store', 'Vary': 'Authorization'})
    else:
        result = _storefront_response(request, payload)
    try:
        client_activity.log_request(request, action="discovery", status_code=result.status_code,
            duration_ms=round((time.perf_counter()-started)*1000),
            outcome="not_modified" if result.status_code == 304 else "served")
    except Exception:
        # Optional telemetry must not turn a valid read into an HTTP 500.
        _log_warn("discovery", "Journal Discovery indisponible")
    return result


from app.services import rom_discovery
from app.rom_system_router import router as rom_system_router
app.include_router(rom_system_router)
from app.rom_supplement_router import router as rom_supplement_router
app.include_router(rom_supplement_router)
from app.rom_payload_router import router as rom_payload_router
app.include_router(rom_payload_router)
from app.core_component_router import router as core_component_router
app.include_router(core_component_router)
from app.rom_identity_router import router as rom_identity_router
app.include_router(rom_identity_router)

@app.get('/api/rom-discovery/bootstrap')
@app.get('/api/rom-discovery/capabilities')
def rom_discovery_bootstrap(request: Request):
    return _discovery_read(request, rom_discovery.bootstrap)

@app.get('/api/rom-discovery/revision')
def rom_discovery_revision(request: Request):
    return _discovery_read(request, rom_discovery.revision)

@app.get('/api/rom-discovery/home')
def rom_discovery_home(request: Request, section_limit: int = Query(12, ge=1, le=24)):
    return _discovery_read(request, rom_discovery.home, section_limit=section_limit)

@app.get('/api/rom-discovery/facets')
def rom_discovery_facets(request: Request, content_type: str = Query('game', pattern='^(game|bios|firmware|demo|utility|all)$'), catalog_revision: str = Query('', max_length=24), platform: str = Query('', max_length=96)):
    return _discovery_read(request, rom_discovery.facets, content_type=content_type, catalog_revision=catalog_revision, platform=platform)

@app.get('/api/rom-discovery/family-home')
def rom_family_home(request: Request):
    from app.services import rom_families
    return _discovery_read(request,rom_families.home)

@app.get('/api/rom-discovery/families')
def rom_family_games(request: Request,q: str=Query('',max_length=150),platform: str=Query('',max_length=96),source: str=Query('',max_length=96),genre: str=Query('',max_length=96),region: str=Query('',max_length=64),language: str=Query('',max_length=32),available_only: bool=False,has_candidates: bool=False,acquirable_only: bool=False,flag: str=Query('',max_length=32,pattern='^[A-Za-z0-9 ._+-]*$'),sort: str=Query('title',max_length=24),limit: int=Query(24,ge=1,le=60),offset: int=Query(0,ge=0,le=200000),content_type: str=Query('game',pattern='^game$'),catalog_revision: str=Query('',max_length=24)):
    from app.services import rom_families
    return _discovery_read(request,rom_families.games,q=q,platform=platform,source=source,genre=genre,region=region,language=language,available_only=available_only,has_candidates=has_candidates,acquirable_only=acquirable_only,flag=flag,sort=sort,limit=limit,offset=offset,content_type=content_type,catalog_revision=catalog_revision)

@app.get('/api/rom-discovery/families/facets')
def rom_family_facets(request: Request,content_type: str=Query('game',pattern='^game$'),catalog_revision: str=Query('',max_length=24),platform: str=Query('',max_length=96)):
    from app.services import rom_families
    return _discovery_read(request,rom_families.facets,content_type=content_type,catalog_revision=catalog_revision,platform=platform)

@app.get('/api/rom-discovery/families/{family_id:path}/releases')
def rom_family_releases(family_id: str,request: Request,platform: str=Query('',max_length=96),source: str=Query('',max_length=96),region: str=Query('',max_length=64),language: str=Query('',max_length=32),limit: int=Query(24,ge=1,le=60),offset: int=Query(0,ge=0,le=200000),catalog_revision: str=Query('',max_length=24)):
    from app.services import rom_families
    return _discovery_read(request,rom_families.releases,fid=family_id,platform=platform,source=source,region=region,language=language,limit=limit,offset=offset,catalog_revision=catalog_revision)

@app.get('/api/rom-discovery/families/{family_id:path}')
def rom_family_detail(family_id: str,request: Request,platform: str=Query('',max_length=96),source: str=Query('',max_length=96),region: str=Query('',max_length=64),language: str=Query('',max_length=32),catalog_revision: str=Query('',max_length=24)):
    from app.services import rom_families
    return _discovery_read(request,rom_families.detail,fid=family_id,platform=platform,source=source,region=region,language=language,catalog_revision=catalog_revision)

@app.get('/api/rom-discovery/games')
def rom_discovery_games(request: Request, q: str = Query('', max_length=150), platform: str = Query('', max_length=96), region: str = Query('',max_length=64), language: str = Query('',max_length=32), source: str = Query('',max_length=96), genre: str = Query('',max_length=96), available_only: bool = False, has_candidates: bool = False, acquirable_only: bool = False, flag: str = Query('', max_length=32, pattern='^[A-Za-z0-9 ._+-]*$'), sort: str = Query('title',max_length=24), limit: int = Query(24, ge=1, le=60), offset: int = Query(0, ge=0, le=200000), content_type: str = Query('game', pattern='^(game|bios|firmware|demo|utility|all)$'), catalog_revision: str = Query('', max_length=24)):
    return _discovery_read(request, rom_discovery.games, q=q, platform=platform, region=region, language=language, source=source, genre=genre, available_only=available_only, has_candidates=has_candidates, acquirable_only=acquirable_only, flag=flag, sort=sort, limit=limit, offset=offset, content_type=content_type, catalog_revision=catalog_revision)

@app.get('/api/rom-discovery/games/{game_id:path}/releases')
def rom_discovery_releases(game_id: str, request: Request, region: str = Query('',max_length=64), language: str = Query('',max_length=32), source: str = Query('',max_length=96), limit: int = Query(24, ge=1, le=60), offset: int = Query(0, ge=0, le=200000), content_type: str = Query('game', pattern='^(game|bios|firmware|demo|utility|all)$'), catalog_revision: str = Query('', max_length=24)):
    return _discovery_read(request, rom_discovery.releases, game_id=game_id, limit=limit, offset=offset, region=region, language=language, source=source, content_type=content_type, catalog_revision=catalog_revision)

@app.get('/api/rom-discovery/games/{game_id:path}')
def rom_discovery_detail(game_id: str, request: Request, source: str = Query('',max_length=96), content_type: str = Query('game', pattern='^(game|bios|firmware|demo|utility|all)$'), catalog_revision: str = Query('', max_length=24), lang: str = Query('', max_length=16, pattern='^([A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?)?$')):
    return _discovery_read(request, rom_discovery.detail, game_id=game_id, source=source, content_type=content_type, catalog_revision=catalog_revision, lang=lang)

@app.get('/api/rom-store-downloads/releases/{release_id}')
def rom_discovery_download(release_id: str, request: Request, canonical_game_id: str = Query('', max_length=128), catalog_revision: str = Query('', max_length=24), emulator: str = Query('',max_length=96), emulator_version: str = Query('',max_length=128), adapter_id: str = Query('',max_length=96), packaging: str = Query('',max_length=32), system_revision: str = Query('',max_length=128), source: str = Query('',max_length=96)):
    if not _store_download_slot():
        return JSONResponse({'detail':'Serveur occupé','code':'rate_limited','retryable':True,'retry_after':2},status_code=429,headers={'Cache-Control':'no-store','Retry-After':'2'})
    try:
        result=rom_discovery.download_release(release_id,canonical_game_id=canonical_game_id,catalog_revision=catalog_revision,emulator=emulator,emulator_version=emulator_version,adapter_id=adapter_id,packaging=packaging,system_revision=system_revision,source=source)
        return JSONResponse(result,headers={'Cache-Control':'private, no-store','Vary':'Authorization'})
    except SelectionContextMismatch as exc:
        return JSONResponse({'code':exc.code,'refreshRequired':True,'retryable':False},status_code=409,headers={'Cache-Control':'private, no-store','Vary':'Authorization'})
    except KeyError:
        return JSONResponse({'detail':'Version ROM absente ou ambiguë','code':'release_not_found','retryable':False},status_code=404,headers={'Cache-Control':'no-store'})
    except ValueError:
        return JSONResponse({'detail':'Liens ROM indisponibles','code':'unsupported_download_address','retryable':False},status_code=409,headers={'Cache-Control':'no-store'})
    except Exception:
        return JSONResponse({'detail':'Index ROM en préparation','code':'index_preparing','retryable':True,'retry_after':2},status_code=503,headers={'Cache-Control':'no-store','Retry-After':'2'})
    finally:
        _STORE_DOWNLOAD_SLOTS.release()


@app.get("/api/discovery/capabilities")
def discovery_capabilities(request: Request):
    return _discovery_read(request, storefront.capabilities)


@app.get("/api/discovery/revision")
def discovery_revision(request: Request):
    return _discovery_read(request, storefront.revision)


@app.get("/api/discovery/cards")
def discovery_cards(request: Request, ids: str = Query("", max_length=8192)):
    requested = [part.strip() for part in ids.split(",") if part.strip()]
    return _discovery_read(request, discovery_store.cards, ids=requested)


@app.get("/api/discovery/metadata")
def discovery_metadata(request: Request, ids: str = Query("", max_length=8192)):
    # Prefer sending IDs in a single request for GameDeck's metadata batches.
    # Validation happens before touching SQLite and no provider API is called.
    requested = [part.strip() for part in ids.split(',') if part.strip()]
    if len(requested) > 100:
        raise HTTPException(400, "100 identifiants maximum")
    return _discovery_read(request, discovery_store.metadata, ids=requested)


@app.get("/api/discovery/home")
def discovery_home(request: Request, section_limit: int = Query(12, ge=1, le=24)):
    return _discovery_read(request, discovery_store.home, section_limit=section_limit)


@app.get('/api/discovery/bootstrap')
def discovery_bootstrap(request: Request):
    return _discovery_read(request, discovery_store.bootstrap)


@app.get('/api/discovery/collections')
def discovery_collections(request: Request):
    return _discovery_read(request, discovery_store.collections)


@app.get('/api/discovery/collections/{collection_id}')
def discovery_collection(collection_id: str, request: Request, limit: int = Query(24, ge=1, le=60),
                         offset: int = Query(0, ge=0, le=200000), available_only: bool = True):
    return _discovery_read(request, discovery_store.collection, collection_id=collection_id,
                           limit=limit, offset=offset, available_only=available_only)


@app.get('/api/discovery-admin/settings')
def discovery_admin_settings():
    return {'settings': discovery_rankings.settings(), 'status': discovery_rankings.status(admin=True)}


@app.post('/api/discovery-admin/settings')
def discovery_admin_save(payload: dict = Body(...)):
    try:
        return {'settings': discovery_rankings.save_settings(payload)}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post('/api/discovery-admin/rankings/refresh')
def discovery_admin_refresh():
    return JSONResponse(discovery_rankings.request_refresh(), status_code=202)


@app.get("/api/discovery/categories")
def discovery_categories(request: Request, limit: int = Query(48, ge=1, le=100),
                         include_extras: bool = False):
    return _discovery_read(request, storefront.categories, limit=limit, include_extras=include_extras)


@app.get("/api/discovery/fixtures/link-quality")
def discovery_link_quality_fixture():
    """Synthetic, deterministic, read-only: no scan, no registry write, no real host."""
    from app.services.link_health import fixture_unit
    return JSONResponse(fixture_unit(), headers={'Cache-Control': 'public, max-age=3600'})


@app.get("/api/discovery/facets")
def discovery_facets(request: Request, kind: str = "genre", limit: int = Query(50, ge=1, le=100),
                     include_extras: bool = False, kinds: str = Query('', max_length=64, pattern='^[a-z,]*$')):
    if kinds:
        # 0.1.349 (GameDeck GD-GSH-DISCOVERY-LATENCY): several lists in one request.
        return _discovery_read(request, storefront.facets_many, kinds=kinds, limit=limit, include_extras=include_extras)
    return _discovery_read(request, storefront.facets, kind=kind, limit=limit, include_extras=include_extras)


@app.get("/api/discovery/recommendations")
def discovery_recommendations(request: Request, seed_ids: str = Query("", max_length=2048), limit: int = Query(24, ge=1, le=60),
                              exclude_ids: str = Query('', max_length=8192)):
    # Caller-selected seeds only. No Steam history, tracking, or player library import.
    seeds = [part.strip() for part in seed_ids.split(",") if part.strip()][:8]
    result = _discovery_read(request, discovery_store.recommendations, seed_ids=seeds, limit=limit,
                             exclude_ids=[part.strip() for part in exclude_ids.split(',') if part.strip()][:100])
    result.headers['Cache-Control'] = 'private, no-store'
    return result


@app.get("/api/discovery/games")
def discovery_games(request: Request, q: str = Query("", max_length=150),
                    genre: str = Query("", max_length=96), theme: str = Query("", max_length=96),
                    mode: str = Query("", max_length=96), platform: str = Query("", max_length=96),
                    source: str = Query("", max_length=96), coop: bool | None = None,
                    multiplayer: bool | None = None, split_screen: bool | None = None, sort: str = "recommended",
                    collection: str = Query("", max_length=32),
                    limit: int = Query(24, ge=1, le=60), offset: int = Query(0, ge=0, le=200000),
                    include_extras: bool = False, search: str = Query("", max_length=150),
                    similar_to: str = Query("", max_length=256), seed: int = Query(0, ge=0, le=2**31),
                    files_platform: str = Query("", max_length=16)):
    # v0.1.218: ``search`` is the name GameDeck rc421–rc441 sends for ``q``.
    # 0.1.418: ``files_platform`` (linux, windows, macos): games with a copy for that system.
    return _discovery_read(request, storefront.games, q=q or search, genre=genre, theme=theme,
        mode=mode, platform=platform, source=source, coop=coop, multiplayer=multiplayer,
        split_screen=split_screen, sort=sort, limit=limit, offset=offset, include_extras=include_extras,
        collection=collection, similar_to=similar_to, seed=seed, files_platform=files_platform)


@app.get("/api/discovery/games/{game_id:path}/similar")
def discovery_similar(game_id: str, request: Request, limit: int = Query(18, ge=1, le=60)):
    return _discovery_read(request, storefront.similar, game_id=game_id, limit=limit)


@app.get('/api/discovery/games/{game_id:path}/releases')
def discovery_releases(game_id: str, request: Request, limit: int = Query(24, ge=1, le=60), offset: int = Query(0, ge=0, le=200000),
                       catalog_revision: str = Query('', max_length=24, pattern='^(?:[a-f0-9]{24})?$')):
    result = _discovery_read(request, storefront.releases, game_id=game_id, limit=limit, offset=offset, catalog_revision=catalog_revision)
    # Installation choices must be refreshed, even when a proxy/client has an ETag.
    result.headers['Cache-Control'] = 'private, no-store'
    return result


@app.get("/api/discovery/games/{game_id:path}")
def discovery_game_detail(game_id: str, request: Request):
    # Route is intentionally after /similar, otherwise path matching would
    # mistake a related-games request for a game detail.
    return _discovery_read(request, discovery_store.detail, game_id=game_id)


def _log_store_download(request, release_id, started, code):
    try:
        client_activity.log_request(request,action='store_download',status_code=code,
            duration_ms=round((time.perf_counter()-started)*1000),resource_id=release_id,
            outcome='served' if code==200 else 'unavailable')
    except Exception:pass


@app.get('/api/store-downloads/releases/{release_id}')
def discovery_download_release(release_id: str, request: Request, canonical_game_id: str = Query('', max_length=256),
                               catalog_revision: str = Query('', max_length=24, pattern='^(?:[a-f0-9]{24})?$'),
                               source_id: str = Query('', max_length=128, pattern='^(?:[A-Za-z0-9][A-Za-z0-9._:-]{0,127})?$'),
                               client_domain: str = Query('',pattern='^(|all|gamedeck|romdeck)$'),
                               execution_revision: str = Query('',max_length=24,pattern='^(|[a-f0-9]{24})$')):
    started=time.perf_counter()
    if not _store_download_slot():
        _log_store_download(request,release_id,started,429)
        return JSONResponse({'detail':'Index des versions occupé','code':'rate_limited','retryable':True,'retry_after':2},status_code=429,headers={'Retry-After':'2','Cache-Control':'no-store'})
    try:
        result = store_downloads.release(release_id, wait=False, canonical_game_id=canonical_game_id, catalog_revision=catalog_revision, source_id=source_id, client_domain=client_domain, execution_revision=execution_revision)
    except SelectionContextMismatch as exc:
        _log_store_download(request,release_id,started,409)
        return JSONResponse({'code': exc.code, 'detail': 'Association jeu/version ou génération périmée.',
            'retryable': False, 'refreshRequired': True}, status_code=409,
            headers={'Cache-Control': 'private, no-store', 'Vary': 'Authorization'})
    except KeyError:
        _log_store_download(request,release_id,started,404)
        return JSONResponse({'detail':'Version absente du catalogue publié','code':'release_not_found','retryable':False},status_code=404,headers={'Cache-Control':'no-store'})
    except ValueError:
        _log_store_download(request,release_id,started,409)
        return JSONResponse({'detail':'Version non exploitable ; vérifie le catalogue', 'code':'unsupported_download_address', 'message':'La version contient une adresse absente ou non prise en charge.', 'retryable':False, 'availability':{'state':'unavailable','reason':'unsupported_download_address','checkedAt':None,'verification':'syntax_only'}},status_code=409,headers={'Cache-Control':'private, no-store','Vary':'Authorization'})
    except Exception as exc:
        _log_store_download(request,release_id,started,503)
        # 0.1.427 (GameDeck GD-GSH-INDEX-503-20261202): a build in progress and a failed one
        # are told apart, with a retry delay that comes from the build itself.
        try:body,status=store_downloads.unavailable_response(exc)
        except Exception:
            body,status={'detail':'Index des versions indisponible','code':'index_unavailable','reason':'unexpected_error','retryable':True,'retry_after':30},503
        headers={'Cache-Control':'no-store'}
        if body.get('retry_after'):headers['Retry-After']=str(int(body['retry_after']))
        return JSONResponse(body,status_code=status,headers=headers)
    finally:
        _STORE_DOWNLOAD_SLOTS.release()
    _log_store_download(request,release_id,started,200)
    return JSONResponse(result, headers={'Cache-Control':'private, no-store','Vary':'Authorization'})


@app.get("/api/catalog-federation")
def gamedeck_catalog_federation():
    """Configured discovery suggestions; no remote requests or hidden auto imports."""
    items = catalog_discovery.secondary_catalogs()
    return {"schema": catalog_discovery.SCHEMA, "contractVersion": 1,
            "items": items, "count": len(items), "maxItems": catalog_discovery.MAX_SECONDARY_CATALOGS,
            "requiresGameDeckConfirmation": True}


@app.post("/api/catalog-federation")
def gamedeck_catalog_federation_update(payload: dict = Body(...)):
    try:
        items = catalog_discovery.save_secondary_catalogs(payload.get("items"))
        # Patch only the top-level JSON trailer of existing catalogues: no identity
        # scan or 400 MiB manifest parse. Existing media/runtime blocks stay intact.
        patched = catalog_discovery.refresh_existing_catalogs()
        return {"ok": True, "items": items, "count": len(items),
                "catalogs": patched, "republishRequired": bool(patched.get("updated")),
                "requiresGameDeckConfirmation": True}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/gamedeck/compatibility")
def gamedeck_compatibility():
    """Cheap, local-only status for the rc415 integrations; never probes remote URLs."""
    output = ROOT / "exports" / "unified"
    index = output / "catalog.index.json"
    full = output / "catalog.json"
    media = media_cache.get_settings()
    resolver = resolver_advertisement.get_settings()
    warnings = media_cache.settings_warnings(media) + resolver_advertisement.settings_warnings(resolver)
    if not index.is_file():
        warnings.append("Index compact absent : génère les exports unified avant la synchro GameDeck")
    if media.get("enabled") and media_cache._auth_mode() != "none":
        warnings.append("GameDeck charge les images sans jeton : active GSH_PUBLIC_MEDIA=1 si le service est protégé")
    is_protected = bool(os.getenv("GSH_AUTH_TOKEN", "").strip())
    discovery_public = not is_protected or os.getenv("GSH_PUBLIC_DISCOVERY", "").strip().lower() in {"1", "true", "yes", "on"}
    discovery_ad = catalog_discovery.storefront_advertisement()
    discovery_state = storefront.status()
    if is_protected and not discovery_public:
        warnings.append("Discovery est protégé : ajoute GSH_PUBLIC_DISCOVERY=1 pour GameDeck (lecture seule)")
    if discovery_public and discovery_ad is None:
        warnings.append("Discovery non annoncé : configure GSH_DISCOVERY_PUBLIC_URL=https://ton-domaine puis republie les catalogues")
    if not discovery_state["indexAvailable"]:
        warnings.append("Discovery sans catalogue : génère d'abord catalog.index.json")
    elif not discovery_state["available"]:
        warnings.append("Discovery attend la création de l'index SQLite : appelle GET /api/discovery/capabilities pour l'initialiser")
    elif discovery_state.get('gameCount') and not discovery_state.get('genresAvailable'):
        warnings.append("Discovery : aucun genre dans les métadonnées indexées. Les catégories de secours (sources, modes, collections) restent accessibles via /api/discovery/categories ; vérifie l'enrichissement IGDB avant de republier.")
    if discovery_state.get("available") and discovery_state.get("eligibleGameCount"):
        percent = float(discovery_state.get("descriptionCoveragePercent") or 0)
        if percent < 20:
            warnings.append(
                f"Discovery : descriptions présentes pour seulement {percent:.2f}% des jeux indexés. "
                "Vérifie l’enrichissement canonique IGDB/Steam et régénère l’index ; "
                "les fiches sans description ne sont pas complétées à la volée."
            )
    if discovery_ad is not None:
        warnings.append(
            "L’URL Discovery annoncée doit répondre publiquement à "
            "/api/discovery/capabilities (HTTP 200). Un HTTP 404 distant avec "
            "une route locale fonctionnelle indique une URL/route de reverse proxy "
            "ou une version déployée incorrecte ; aucun changement de facettes ne peut résoudre ce 404."
        )
    from app.services.discovery_access import effective_access
    return {
        "effectiveAccess":effective_access(),
        "schema": "gamesourcehub-gamedeck-compatibility-v1",
        "client": "GameDeck 2.2.0-rc415+",
        "catalogSet": {"schema": catalog_discovery.SCHEMA,
                       "linkedCatalogs": len(catalog_discovery.secondary_catalogs()),
                       "autoImportSecondary": False},
        "compactIndex": {"available": index.is_file(), "bytes": index.stat().st_size if index.is_file() else 0},
        "fullCatalog": {"available": full.is_file()},
        "mediaService": {"enabled": bool(media.get("enabled")), "public": media_cache._auth_mode() == "none", "contractVersion": media_cache.CONTRACT_VERSION},
        "storefrontDiscovery": discovery_state,
        "discoveryIntegration": {
            "publicReadEnabled": discovery_public,
            "advertised": discovery_ad is not None,
            "advertisedBaseUrl": discovery_ad.get("baseUrl") if discovery_ad else None,
            "requiresRepublishAfterUrlChange": True,
            "configuration": {
                "publicReadEnv": "GSH_PUBLIC_DISCOVERY=1",
                "urlEnv": "GSH_DISCOVERY_PUBLIC_URL=https://ton-domaine",
                "mediaReadEnv": "GSH_PUBLIC_MEDIA=1",
            },
        },
        "runtimeResolver": {"enabled": bool(resolver.get("enabled")), "public": resolver_advertisement._auth_mode() == "none"},
        "warnings": warnings, "remoteReachabilityChecked": False,
    }


_PUBLIC_CHECK_PATHS = (
    ("media", "/api/media/capabilities"),
    ("discovery", "/api/discovery/capabilities"),
    ("discoveryViaMedia", "/api/media/discovery/capabilities"),
)


def _public_probe(url: str) -> dict:
    """One GET on GameSourceHub's own advertised public URL (never a user-supplied one)."""
    import urllib.error
    import urllib.request
    started = time.perf_counter()
    req = urllib.request.Request(url, headers={"User-Agent": "GameSourceHub-public-check/1",
                                               "Accept": "application/json"})
    status, headers, error = 0, {}, ""
    try:
        with urllib.request.urlopen(req, timeout=6) as response:  # noqa: S310 - own public URL
            status, headers = int(response.status), dict(response.headers)
            response.read(4096)
    except urllib.error.HTTPError as exc:
        status, headers = int(exc.code), dict(exc.headers or {})
    except Exception as exc:  # DNS, TLS, timeout, hairpin NAT refused…
        error = type(exc).__name__
    lowered = {str(k).casefold(): str(v) for k, v in headers.items()}
    return {
        "status": status,
        "gameSourceHub": "x-gamesourcehub" in lowered or "x-gsh-discovery-schema" in lowered,
        "server": lowered.get("server", "")[:40],
        "error": error,
        "ms": round((time.perf_counter() - started) * 1000),
    }


@app.post("/api/gamedeck/public-check")
def gamedeck_public_check():
    """v0.1.218: does the *public* URL that GameDeck uses reach GameSourceHub?

    The local Discovery test answered 200 while GameDeck got a 404 from the reverse
    proxy. This checks the advertised base (Discovery URL, else media URL) from the
    server itself: media, Discovery and the /api/media/discovery/ alias. Admin only;
    only GameSourceHub's own configured HTTPS URL is contacted.
    """
    ad = catalog_discovery.storefront_advertisement()
    media = media_cache.get_settings()
    base = (ad or {}).get("baseUrl") or (str(media.get("base_url") or "").rstrip("/") if media.get("enabled") else "")
    if not base or not str(base).startswith("https://"):
        return {"ok": False, "checked": False, "base": base or None,
                "error": "Aucune URL publique HTTPS configurée (GSH_DISCOVERY_PUBLIC_URL ou URL publique du service média)"}
    results = {name: _public_probe(base.rstrip("/") + path) for name, path in _PUBLIC_CHECK_PATHS}
    direct = results["discovery"]
    alias = results["discoveryViaMedia"]
    if direct["status"] == 200 and direct["gameSourceHub"]:
        verdict = "ok"
    elif alias["status"] == 200 and alias["gameSourceHub"]:
        verdict = "alias_only"
    elif direct["status"] and not direct["gameSourceHub"]:
        verdict = "proxy_blocks_discovery"
    elif direct["status"]:
        verdict = "gamesourcehub_error"
    else:
        verdict = "unreachable"
    return {"ok": verdict in {"ok", "alias_only"}, "checked": True, "base": base, "verdict": verdict,
            "results": results, "advertised": ad is not None}


@app.get("/api/runtime-resolver")
def runtime_resolver_settings():
    settings = resolver_advertisement.get_settings()
    stored_error = resolver_advertisement.stored_settings_error()
    warnings = resolver_advertisement.settings_warnings(settings)
    if stored_error:
        warnings.insert(0, f"Réglage enregistré ignoré : {stored_error}")
    return {
        **settings,
        "advertisement": resolver_advertisement.advertisement(settings),
        "env_override": bool(__import__("os").getenv("GSH_RESOLVER_PUBLIC_URL")),
        "warnings": warnings,
    }


@app.post("/api/runtime-resolver")
def runtime_resolver_update(payload: dict = Body(...)):
    try:
        stored_settings = resolver_advertisement.save_settings(payload)
        # Deployment-level GSH_RESOLVER_PUBLIC_URL is authoritative immediately, not
        # only after the next restart/build. Keep the stored UI values for a future
        # deployment where the env override is removed, but publish the effective one.
        settings = resolver_advertisement.get_settings()
        patched = resolver_advertisement.refresh_existing_catalogs(settings)
        return {
            "ok": True,
            "settings": settings,
            "stored_settings": stored_settings,
            "advertisement": resolver_advertisement.advertisement(settings),
            "catalogs": patched,
            "env_override": bool(__import__("os").getenv("GSH_RESOLVER_PUBLIC_URL")),
            "warnings": resolver_advertisement.settings_warnings(settings),
        }
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except (RuntimeError, OSError) as exc:
        raise HTTPException(503, f"Configuration résolveur / mise à jour des catalogues impossible : {exc}")


def _resolver_concurrency() -> int:
    import os
    try:
        return max(1, min(int(os.getenv("GSH_RESOLVER_CONCURRENCY") or 4), 16))
    except ValueError:
        return 4


# One resolution can hold a worker thread for up to ~45 s and may start Chromium
# (PearCrypt). FastAPI runs sync endpoints in a shared 40-thread pool: without a bound,
# a burst of GameDeck resolves (or anyone, with GSH_PUBLIC_RESOLVER=1) could occupy
# every thread and freeze the whole admin/API. Excess requests get a fast 429.
_RESOLVER_SLOTS = threading.BoundedSemaphore(_resolver_concurrency())
_RESOLVER_QUEUE_SECONDS = 10.0


@app.post("/api/download-resolver/resolve")
def download_resolver_resolve(request: Request, payload: dict = Body(...)):
    started = time.perf_counter()
    target_host = client_activity.resolver_target_host(payload)
    source = str(payload.get("source") or "").strip().casefold()[:96]
    requested_resolver = str(payload.get("mode") or payload.get("resolver") or "").strip().casefold()[:96]
    if not _RESOLVER_SLOTS.acquire(timeout=_RESOLVER_QUEUE_SECONDS):
        client_activity.log_request(
            request, action="resolve", status_code=429,
            duration_ms=round((time.perf_counter() - started) * 1000), source=source,
            resolver=requested_resolver, target_host=target_host, outcome="queue_busy",
            detail="resolver_concurrency_limit",
        )
        return JSONResponse({'detail':'Trop de résolutions simultanées, réessaie dans quelques secondes.',
            'code':'rate_limited','retryable':True,'retry_after':5},status_code=429,
            headers={'Retry-After':'5','Cache-Control':'no-store'})
    try:
        result = download_resolution.resolve_download(payload)
        client_activity.log_request(
            request, action="resolve", status_code=200,
            duration_ms=round((time.perf_counter() - started) * 1000),
            source=str(result.get("source") or source),
            resolver=str(result.get("resolver") or requested_resolver),
            target_host=target_host, final_host=client_activity.resolved_host(result),
            outcome=str(result.get("status") or "ok"),
            readiness=str(result.get("download_readiness") or ""),
            detail=f"targets={int(result.get('target_count') or 0)}; ready={int(result.get('ready_target_count') or 0)}",
        )
        response_headers={'Cache-Control':'private, no-store','Vary':'Authorization'}
        if result.get('retry_after') is not None: response_headers['Retry-After']=str(result['retry_after'])
        return JSONResponse(result,headers=response_headers)
    except ValueError as exc:
        client_activity.log_request(
            request, action="resolve", status_code=400,
            duration_ms=round((time.perf_counter() - started) * 1000), source=source,
            resolver=requested_resolver, target_host=target_host, outcome="invalid_request",
            detail=type(exc).__name__,
        )
        raise HTTPException(400, str(exc))
    except Exception as exc:
        client_activity.log_request(
            request, action="resolve", status_code=500,
            duration_ms=round((time.perf_counter() - started) * 1000), source=source,
            resolver=requested_resolver, target_host=target_host, outcome="error",
            detail=type(exc).__name__,
        )
        raise
    finally:
        _RESOLVER_SLOTS.release()


@app.get('/api/client-activity/traces/{trace_id}')
def get_client_trace(trace_id: str, window: int = Query(2000, ge=1, le=2000)):
    import re
    from app.services.api_diagnostics import diagnostic
    if not re.fullmatch('[a-f0-9]{32}', trace_id):
        raise HTTPException(400, 'Identifiant de trace invalide')
    rows = db.list_client_requests(limit=window)
    matches = []
    for row in rows:
        value = diagnostic(row)
        if value and value['traceId'] == trace_id:
            matches.append({**row, 'diagnostic': value})
    return JSONResponse({'schema': 'gamesourcehub-api-trace-v1', 'traceId': trace_id,
        'items': matches, 'found': bool(matches), 'searchedRows': len(rows),
        'windowLimit': window, 'coverage': 'bounded_sampled_journal',
        'absenceProvesRequestDidNotArrive': False}, headers={'Cache-Control': 'private, no-store'})


@app.get("/api/client-activity")
def get_client_activity(
    limit: int = 200, client: str = "", action: str = "", after_id: int = 0,
    include_summary: bool = True,
):
    cursor = max(0, int(after_id or 0))
    rows = db.list_client_requests(limit=limit, after_id=cursor, client=client, action=action)
    from app.services.api_diagnostics import diagnostic
    for row in rows:
        value = diagnostic(row)
        if value is not None:
            row['diagnostic'] = value
    result = {
        "schema": "gamesourcehub-client-activity-v3",
        "items": rows,
        "count": len(rows),
        # Full reads are DESC, cursor reads are ASC: max(id) works for both and lets
        # the UI poll only new events instead of retransferring the latest 250 rows.
        "last_id": max((int(row["id"]) for row in rows), default=cursor),
        "after_id": cursor,
    }
    # The GameDeck tab polls events every few seconds. The 24 h aggregate queries scan
    # a much larger window and do not need that cadence; callers can request them only
    # on first load / every ~15 s. The default stays True for API compatibility.
    if include_summary:
        # 0.1.445: shared with the overview for 30 s (copies, so the rows below can be edited).
        from app.services.api_health import dashboard as api_health_dashboard
        shared = api_health_dashboard(24)
        result["summary24h"] = shared["summary"]
        result["clients24h"] = shared["clients"]
        hosts = shared["mediaHosts"]
        for host in hosts:
            try:
                host["runtime_health"] = media_cache.host_health(str(host.get("host") or ""))
            except Exception:
                host["runtime_health"] = {"degraded": False}
        result["mediaHosts24h"] = hosts
    return result


@app.get("/api/client-activity/logs.txt")
def client_activity_logs_download():
    payload = client_activity.render_logs_text().encode("utf-8")
    return Response(
        content=payload, media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="gamesourcehub-gamedeck-api-logs.txt"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/plugins")
def plugins():
    out = []
    schedules = db.list_schedules()
    for slug, cls in PLUGINS.items():
        st = db.get_source_config(slug)
        cfg = {f.key: f.default for f in cls.fields if f.default is not None}
        cfg.update(st.get("config") or {})
        safe = {}
        secret_keys = {f.key for f in cls.fields if f.secret}
        for k, v in cfg.items():
            safe[k] = "••••••••" if k in secret_keys and v else v
        schema = cls.ui_schema()
        from app.services.source_labels import display as display_label
        if display_label(schema.get("name")) != schema.get("name"):
            # 0.1.309: readable label; the published source name stays in technicalName.
            schema = {**schema, "name": display_label(schema["name"]), "technicalName": schema["name"]}
        chosen = source_packages.clean_display_name(cfg.get(source_packages.DISPLAY_NAME_KEY))
        if chosen:
            # 0.1.408: the name chosen in the console; the published identity does not change.
            schema = {**schema, "originalName": schema["name"], "technicalName": schema.get("technicalName") or schema["name"],
                      "name": chosen, "customName": True}
        out.append({
            **schema,
            "enabled": st.get("enabled", True),
            "config": safe,
            "config_error": st.get("config_error"),
            "schedules": sum(1 for x in schedules if x.get("source_slug") == slug and x.get("enabled")),
            "package": source_packages.package_of(slug),
        })
    return out


@app.get("/api/cloudflare-solver")
def cloudflare_solver_status():
    """0.1.452: the FlareSolverr/Byparr service used by scans that meet Cloudflare."""
    from app.services import cloudflare_solver
    return cloudflare_solver.status()


@app.post("/api/cloudflare-solver")
def cloudflare_solver_save(payload: dict = Body(default={})):
    """Body ``{"url": ""}`` automatic, ``"off"``, or the service address."""
    from app.services import cloudflare_solver
    value = str(payload.get("url") or "").strip()
    if value and value.casefold() not in cloudflare_solver.OFF:
        try:
            cloudflare_solver.solver_endpoint(value)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    db.set_app_config(cloudflare_solver.GLOBAL_KEY, "off" if value.casefold() in cloudflare_solver.OFF else value)
    cloudflare_solver.discover(refresh=True)
    return cloudflare_solver.status()


@app.post("/api/plugins/{slug}/config")
def save_plugin(slug: str, payload: dict = Body(...)):
    if slug not in PLUGINS:
        raise HTTPException(404, "Source inconnue")
    current = db.get_source_config(slug).get("config") or {}
    cls = PLUGINS[slug]
    try:
        incoming = cls.validate_config_patch(payload.get("config", {}))
        enabled = payload.get("enabled", db.get_source_config(slug).get("enabled", True))
        if not isinstance(enabled, bool):
            raise ValueError("enabled : booléen attendu")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    current.update(incoming)
    db.set_source_config(slug, enabled, current)
    return {"ok": True}


@app.post("/api/plugins/{slug}/choices/{key}")
def plugin_field_choices(slug: str, key: str, payload: dict = Body(default={})):
    """0.1.421: values a source offers for one of its « choices » settings (Prowlarr indexers…).

    The console sends the settings typed in the form, saved or not; an empty secret keeps the
    saved one. Nothing is saved here. The source reads its service with these settings and
    answers ``items`` (value, label, detail); a refusal comes back as 422 with its message,
    which never holds a secret (address and key are not echoed).
    """
    cls = PLUGINS.get(slug)
    field = next((f for f in getattr(cls, "fields", ()) if f.key == key), None) if cls else None
    if field is None or field.kind != "choices":
        raise HTTPException(404, {"code": "choices_unsupported", "message": "Réglage sans liste à cocher."})
    raw = payload.get("config") if isinstance(payload, dict) else None
    try:
        patch = cls.validate_config_patch({k: v for k, v in (raw or {}).items() if k != key}) if raw else {}
    except ValueError as exc:
        raise HTTPException(422, {"code": "invalid_settings", "message": str(exc)}) from exc
    config = source_packages.effective_config(slug)
    config.update(patch)
    plugin = source_packages.create(slug, config)
    try:
        items = plugin.field_choices(key)
    except NotImplementedError:
        raise HTTPException(404, {"code": "choices_unsupported", "message": "Cette source ne propose pas de liste."})
    except ValueError as exc:
        raise HTTPException(422, {"code": "choices_unavailable", "message": str(exc)[:300]}) from exc
    finally:
        close = getattr(plugin, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    clean = []
    for item in items or []:
        if not isinstance(item, dict) or not str(item.get("value") or "").strip():
            continue
        clean.append({"value": str(item["value"])[:200], "label": str(item.get("label") or item["value"])[:200],
                      "detail": str(item.get("detail") or "")[:300] or None, "group": str(item.get("group") or "")[:80] or None})
        if len(clean) >= 500:
            break
    saved = (db.get_source_config(slug).get("config") or {}).get(key)
    return {"ok": True, "key": key, "items": clean, "count": len(clean),
            "selected": [v for v in (saved if isinstance(saved, list) else []) if isinstance(v, str)]}


@app.post("/api/plugins/{slug}/name")
def rename_plugin(slug: str, payload: dict = Body(...)):
    """0.1.408: the name a source shows (empty: back to its own name).

    0.1.411: GameDeck and ROMDeck see the new name too, in the API answers at once and in the
    exported catalogues as they are downloaded or published. The source's id, its published
    ``source_id`` and its release ids never change; the server's data keeps the original name.
    """
    if slug not in PLUGINS:
        raise HTTPException(404, "Source inconnue")
    raw = payload.get("name")
    if raw is not None and not isinstance(raw, str):
        raise HTTPException(422, "Nom : texte attendu")
    name = source_packages.clean_display_name(raw or "")
    if (raw or "").strip() and not name:
        raise HTTPException(422, "Nom de 1 à 80 caractères, sans caractère de contrôle")
    from app.services import source_names
    if name and source_names.name_taken(slug, name):
        # Clients filter versions by the name they show: two sources must not share one.
        raise HTTPException(422, "Nom déjà utilisé par une autre source")
    state = db.get_source_config(slug)
    config = dict(state.get("config") or {})
    if name:
        config[source_packages.DISPLAY_NAME_KEY] = name
    else:
        config.pop(source_packages.DISPLAY_NAME_KEY, None)
    db.set_source_config(slug, bool(state.get("enabled", True)), config)
    source_names.invalidate()
    return {"ok": True, "slug": slug, "name": source_packages.display_name(slug), "customName": bool(name),
            "originalName": str(getattr(PLUGINS.get(slug), "name", slug)), "clientsSeeNewName": True}


_LOGIN_ATTEMPTS: dict[str, list[float]] = {}


@app.post("/api/plugins/{slug}/login")
def plugin_login(slug: str, payload: dict = Body(...)):
    """0.1.408: sign a source in to its site with the member's account, once.

    The password is used for this sign-in only: never stored, logged, exported or echoed.
    Only the session settings the source returns (its secret cookie fields) are saved.
    """
    import time as _time
    from app.plugins.base import AccountLoginError
    from app.services.runner import is_running

    cls = PLUGINS.get(slug)
    if cls is None or getattr(cls, "account_login", False) is not True:
        raise HTTPException(404, {"code": "login_unsupported", "message": "Cette source ne propose pas de connexion à un compte."})
    username, password = payload.get("username"), payload.get("password")
    for value, limit in ((username, 200), (password, 500)):
        if not isinstance(value, str) or not 0 < len(value) <= limit or any(ord(c) < 32 for c in value):
            raise HTTPException(422, {"code": "invalid_credentials", "message": "Identifiant et mot de passe requis."})
    now = _time.monotonic()
    recent = [t for t in _LOGIN_ATTEMPTS.get(slug, []) if now - t < 900]
    if len(recent) >= 5:
        # A forum locks an account (or asks for a CAPTCHA) after a few failures.
        raise HTTPException(429, {"code": "login_rate_limited", "message": "Trop d’essais : réessayer dans un quart d’heure."})
    _LOGIN_ATTEMPTS[slug] = recent + [now]
    if is_running(slug):
        raise HTTPException(409, {"code": "source_running", "message": "Un scan de cette source est en cours : se connecter après."})
    plugin = source_packages.create(slug, source_packages.effective_config(slug))
    try:
        patch = plugin.login(username, password)
    except AccountLoginError as exc:
        raise HTTPException(422, {"code": exc.code, "message": str(exc)[:300]})
    except Exception as exc:  # Never echo a message that could hold what was typed.
        raise HTTPException(502, {"code": "login_failed", "message": f"Connexion impossible ({type(exc).__name__})."})
    finally:
        close = getattr(plugin, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    return _save_login_patch(cls, slug, patch)


def _save_login_patch(cls, slug: str, patch) -> dict:
    """Keep only the source's declared secret fields from a sign-in, and save them."""
    from datetime import datetime as _dt, timezone as _tz
    from app.plugins.sdk import save_settings
    secret = {f.key for f in cls.fields if f.secret}
    patch = {k: v for k, v in dict(patch or {}).items() if k in secret and isinstance(v, str) and v}
    if not patch:
        raise HTTPException(502, {"code": "login_failed", "message": "Connexion sans session à enregistrer."})
    saved_at = _dt.now(_tz.utc).isoformat(timespec="seconds")
    save_settings(slug, {**patch, "account_session_saved_at": saved_at})
    _LOGIN_ATTEMPTS.pop(slug, None)
    return {"ok": True, "savedAt": saved_at, "savedFields": sorted(patch)}


_SIGNIN_MESSAGES = {
    "human_session_busy": "Une autre fenêtre de vérification est déjà ouverte : réessayer dans quelques minutes.",
    "human_session_expired": "Temps écoulé (3 minutes) : recommencer.",
    "signin_session_not_found": "Connexion expirée ou annulée : recommencer.",
    "signin_origin_changed": "La page a quitté le site de la source : connexion arrêtée.",
    "signin_form_missing": "Formulaire de connexion introuvable sur le site.",
    "signin_captcha_missing": "Le site n’affiche pas de vérification reconnue : se connecter depuis un navigateur.",
    "signin_captcha_unanswered": "Répondre d’abord à la vérification.",
    "human_frame_stale": "L’image a changé : la recharger.",
    "human_action_busy": "Action en cours : patienter.",
    "human_widget_unsupported": "Vérification impossible à afficher ici.",
    "human_browser_unavailable": "Navigateur du serveur indisponible.",
}


def _signin_error(exc) -> HTTPException:
    return HTTPException(exc.status, {"code": exc.code, "message": _SIGNIN_MESSAGES.get(exc.code, "Connexion impossible.")})


def _signin_source(slug: str):
    cls = PLUGINS.get(slug)
    if cls is None or getattr(cls, "account_login", False) != "captcha":
        raise HTTPException(404, {"code": "login_unsupported", "message": "Cette source ne propose pas cette connexion."})
    return cls


@app.post("/api/plugins/{slug}/login/start")
def plugin_signin_start(slug: str, payload: dict = Body(...)):
    """0.1.411: sign in on a form that asks a CAPTCHA, answered by the member in the console.

    The server's browser fills the form with the account typed here (used for this attempt
    only, never stored) and returns the CAPTCHA box as an image. Nothing is solved by the server.
    """
    import time as _time
    from app.services import account_signin
    from app.services.human_challenge import ChallengeError
    from app.services.runner import is_running
    _signin_source(slug)
    username, password = payload.get("username"), payload.get("password")
    for value, limit in ((username, 200), (password, 500)):
        if not isinstance(value, str) or not 0 < len(value) <= limit or any(ord(c) < 32 for c in value):
            raise HTTPException(422, {"code": "invalid_credentials", "message": "Identifiant et mot de passe requis."})
    now = _time.monotonic()
    recent = [t for t in _LOGIN_ATTEMPTS.get(slug, []) if now - t < 900]
    if len(recent) >= 5:
        raise HTTPException(429, {"code": "login_rate_limited", "message": "Trop d’essais : réessayer dans un quart d’heure."})
    _LOGIN_ATTEMPTS[slug] = recent + [now]
    if is_running(slug):
        raise HTTPException(409, {"code": "source_running", "message": "Un scan de cette source est en cours : se connecter après."})
    plugin = source_packages.create(slug, source_packages.effective_config(slug))
    try:
        spec = plugin.signin_spec()
        return account_signin.start(slug, spec, username, password)
    except ChallengeError as exc:
        raise _signin_error(exc)


@app.post("/api/plugins/{slug}/login/{action}")
def plugin_signin_step(slug: str, action: str, payload: dict = Body(...)):
    """0.1.411: ``frame`` (new image), ``input`` (the member's click), ``send``, ``cancel``."""
    from app.plugins.base import AccountLoginError
    from app.services import account_signin
    from app.services.human_challenge import ChallengeError
    cls = _signin_source(slug)
    sid, lease = payload.get("sessionId"), payload.get("lease")
    try:
        if action in {"frame", "cancel"}:
            return account_signin.act(sid, lease, action)
        if action == "input":
            return account_signin.act(sid, lease, "input", {k: payload[k] for k in ("frameId", "action", "x", "y", "points", "key") if k in payload})
        if action != "send":
            raise HTTPException(404, {"code": "unknown_action", "message": "Action inconnue."})
        owner, cookies = account_signin.send(sid, lease)
    except ChallengeError as exc:
        raise _signin_error(exc)
    if owner != slug:
        raise HTTPException(404, {"code": "signin_session_not_found", "message": _SIGNIN_MESSAGES["signin_session_not_found"]})
    plugin = source_packages.create(slug, source_packages.effective_config(slug))
    try:
        patch = plugin.signin_settings(cookies)
    except AccountLoginError as exc:
        raise HTTPException(422, {"code": exc.code, "message": str(exc)[:300]})
    except Exception as exc:
        raise HTTPException(502, {"code": "login_failed", "message": f"Connexion impossible ({type(exc).__name__})."})
    return _save_login_patch(cls, slug, patch)


@app.post("/api/plugins/{slug}/run")
def run(slug: str, payload: dict = Body(default={})):
    if slug not in PLUGINS:
        raise HTTPException(404, "Source inconnue")
    try:
        jid = run_source(slug, payload.get("mode") or "incremental", origin="manual",
                         exhaustive=bool(payload.get("exhaustive")))
    except Exception as exc:
        raise HTTPException(409, str(exc))
    return {"job_id": jid}


@app.get("/api/jobs")
def jobs(source: str = "", status: str = "", exclude_source: str = "", limit: int = 100, fields: str = ""):
    # 0.1.445: optional filters (comma lists) for the console; without them the answer
    # is exactly the former one (the 100 most recent jobs).
    # 0.1.454: ``fields=list`` keeps only the counters of each summary (the list view
    # never shows the rest, which can weigh hundreds of kilobytes per scan).
    from app.services.ops_activity import list_jobs as filtered_jobs, trim_job_summaries
    if not (source or status or exclude_source) and limit == 100:
        rows = db.list_jobs(100)
    else:
        rows = filtered_jobs(source=source, status=status, exclude_source=exclude_source, limit=limit)
    return trim_job_summaries(rows) if fields == "list" else rows


@app.post("/api/jobs/purge")
def purge_jobs(payload: dict = Body(default={})):
    try:
        keep_last = max(0, min(int(payload.get("keep_last", 20) or 0), 10000))
        return {"ok": True, **purge_finished_jobs_now(keep_last=keep_last)}
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: int):
    try:
        result = cancel_source_job(job_id)
    except KeyError:
        raise HTTPException(404, "Tâche inconnue")
    if result.get("accepted") is False and result.get("reason") == "worker_not_managed_by_current_process":
        identity_result = cancel_identity_reindex(job_id)
        if identity_result.get("accepted"):
            return identity_result
        raise HTTPException(409, "Cette tâche a été lancée par un autre démarrage du serveur : impossible de l’arrêter d’ici.")
    return result


@app.get("/api/jobs/{job_id}")
def job(job_id: int, after_log_id: int = 0, log_limit: int = 600):
    d = db.get_job(job_id, after_log_id=after_log_id, log_limit=log_limit)
    if not d:
        raise HTTPException(404, "Tâche inconnue")
    return d


@app.get("/api/jobs/{job_id}/logs.txt")
def job_logs_download(job_id: int):
    if not db.get_job(job_id, after_log_id=0, log_limit=50):
        raise HTTPException(404, "Tâche inconnue")
    text = render_job_logs_text(job_id)
    payload = text.encode("utf-8")
    headers = {
        "Content-Disposition": f'attachment; filename="gamesourcehub-job-{job_id:06d}-logs.txt"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return Response(content=payload, media_type="text/plain; charset=utf-8", headers=headers)


@app.get("/api/job-exports/logs.txt")
def all_job_logs_download():
    payload = render_all_job_logs_text().encode("utf-8")
    return Response(
        content=payload,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="gamesourcehub-jobs-logs.txt"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/jobs/{job_id}/diagnostics")
def job_diagnostics_download(job_id: int):
    try:
        path = build_job_diagnostic_zip(job_id)
    except KeyError:
        raise HTTPException(404, "Tâche inconnue")
    except Exception as exc:
        raise HTTPException(500, f"Export diagnostic impossible: {exc}")
    return FileResponse(str(path), filename=path.name, media_type="application/zip")


@app.get("/api/job-exports/diagnostics.zip")
def all_jobs_diagnostics_download():
    try:
        path = build_global_diagnostic_zip()
    except Exception as exc:
        raise HTTPException(500, f"Export diagnostic global impossible: {exc}")
    return FileResponse(str(path), filename=path.name, media_type="application/zip")


@app.get("/api/scheduler/status")
def get_scheduler_status():
    return scheduler_status()


@app.get("/api/schedules")
def schedules():
    return db.list_schedules()


@app.post("/api/schedules/preview")
def preview_schedule(payload: dict = Body(...)):
    try:
        data = normalize_schedule_payload(payload)
        data["id"] = 0
        return {"ok": True, "normalized": data, "next_run_at": next_run(data)}
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/schedules")
def create_schedule(payload: dict = Body(...)):
    try:
        data = normalize_schedule_payload(payload)
        data["next_run_at"] = next_run(data) if data.get("enabled") else None
        schedule_id = db.create_schedule(data)
        from app.services.scheduler import wake as wake_scheduler
        wake_scheduler()
        return db.get_schedule(schedule_id)
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.put("/api/schedules/{schedule_id}")
def update_schedule(schedule_id: int, payload: dict = Body(...)):
    current = db.get_schedule(schedule_id)
    if not current:
        raise HTTPException(404, "Planification inconnue")
    try:
        data = normalize_schedule_payload(payload, current)
        db.update_schedule(schedule_id, data)
        updated = db.get_schedule(schedule_id)
        if updated:
            prepare_schedule_runtime(updated, force_recalculate=True)
        return db.get_schedule(schedule_id)
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.delete("/api/schedules/{schedule_id}")
def delete_schedule(schedule_id: int):
    if not db.get_schedule(schedule_id):
        raise HTTPException(404, "Planification inconnue")
    db.delete_schedule(schedule_id)
    return {"ok": True}


@app.post("/api/schedules/{schedule_id}/toggle")
def toggle_schedule(schedule_id: int, payload: dict = Body(default={})):
    current = db.get_schedule(schedule_id)
    if not current:
        raise HTTPException(404, "Planification inconnue")
    data = normalize_schedule_payload(
        {**current, "enabled": bool(payload.get("enabled", not current.get("enabled")))}, current
    )
    db.update_schedule(schedule_id, data)
    updated = db.get_schedule(schedule_id)
    if updated:
        prepare_schedule_runtime(updated, force_recalculate=bool(updated.get("enabled")))
    return db.get_schedule(schedule_id)


@app.post("/api/schedules/{schedule_id}/run")
def run_schedule(schedule_id: int):
    if not db.get_schedule(schedule_id):
        raise HTTPException(404, "Planification inconnue")
    try:
        jid = run_schedule_now(schedule_id)
        if jid is None:
            raise RuntimeError("Source désactivée")
        return {"job_id": jid}
    except Exception as exc:
        raise HTTPException(409, str(exc))


@app.get("/api/maintenance")
def maintenance_get():
    return {"settings": get_maintenance_settings(), "last_cleanup": db.get_app_config("maintenance_last_cleanup", None)}


@app.post("/api/maintenance")
def maintenance_set(payload: dict = Body(...)):
    try:
        return {"ok": True, "settings": set_maintenance_settings(payload)}
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/maintenance/cleanup")
def maintenance_cleanup():
    try:
        return {"ok": True, **run_cleanup()}
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/config-backup")
def config_backup(include_secrets: bool = False):
    payload = export_config(include_secrets=include_secrets)
    headers = {
        "Content-Disposition": 'attachment; filename="gamesourcehub-config-backup.json"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return JSONResponse(content=payload, headers=headers)


@app.get("/api/config-backup/full")
def config_backup_full():
    """Explicit sensitive backup including all configured API/provider secrets."""
    payload = export_config(include_secrets=True)
    headers = {
        "Content-Disposition": 'attachment; filename="gamesourcehub-config-full-sensitive.json"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return JSONResponse(content=payload, headers=headers)


@app.post("/api/config-import")
def config_import(payload: dict = Body(...)):
    try:
        return {"ok": True, **import_config(payload)}
    except Exception as exc:
        raise HTTPException(400, str(exc))


_STATE_EXPORT_STALE_SECONDS = 3600.0


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _state_export_dir() -> Path:
    """Spool directory for results downloads, swept of files a crash left behind."""
    directory = ROOT / "data" / "state-export-tmp"
    directory.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - _STATE_EXPORT_STALE_SECONDS
    for old in directory.glob("results-*.zip"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    return directory


@app.get("/api/state-backup")
def state_backup_download():
    # v0.1.182: spool the archive on the data filesystem and stream it, instead of
    # building it in a BytesIO and copying it into the response (2x its size in RAM).
    fd, name = tempfile.mkstemp(prefix="results-", suffix=".zip", dir=str(_state_export_dir()))
    os.close(fd)
    path = Path(name)
    try:
        meta = write_state_backup(path)
    except Exception as exc:
        _unlink_quietly(path)
        raise HTTPException(500, f"Sauvegarde des résultats impossible: {exc}")
    stamp = str(meta.get("exported_at") or "backup").replace(":", "-").replace("+", "-")
    headers = {
        "Content-Disposition": f'attachment; filename="gamesourcehub-results-{stamp}.zip"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return FileResponse(str(path), media_type="application/zip", headers=headers, background=BackgroundTask(_unlink_quietly, path))


@app.get("/api/state-summary")
def state_backup_summary():
    return state_summary()


def _refuse_during_big_build() -> None:
    """0.1.445: the PC and ROM rebuilds run one at a time; a request does not wait hours."""
    from app.services import admission
    if admission.big_build_running():
        raise HTTPException(409, "Une reconstruction est déjà en cours : réessaie après sa fin")


@app.post("/api/rebuild-exports")
def rebuild_exports_from_state():
    runtime = runtime_status()
    if int(runtime.get("running_count") or 0) > 0:
        raise HTTPException(409, "Attends la fin des scans avant de reconstruire les exports")
    _refuse_during_big_build()
    try:
        return {"ok": True, **build_unified()}
    except Exception as exc:
        raise HTTPException(500, f"Reconstruction des exports impossible: {exc}")


@app.post("/api/rebuild-rom-exports")
def rebuild_rom_exports_from_state():
    runtime = runtime_status()
    if int(runtime.get("running_count") or 0) > 0:
        raise HTTPException(409, "Attends la fin des scans avant de reconstruire les exports ROM")
    _refuse_during_big_build()
    try:
        return {"ok": True, **build_rom_unified()}
    except Exception as exc:
        raise HTTPException(500, f"Reconstruction des exports ROM impossible: {exc}")


@app.get("/api/state-import-status")
def state_backup_import_status():
    return post_import_status()


@app.post("/api/state-import")
async def state_backup_import(request: Request):
    runtime = runtime_status()
    if int(runtime.get("running_count") or 0) > 0:
        raise HTTPException(409, "Arrête les scans en cours avant de restaurer les résultats")

    max_bytes = int(state_backup_service.MAX_ARCHIVE_BYTES)
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > max_bytes:
                raise HTTPException(
                    413,
                    f"Archive trop volumineuse (> {max_bytes // (1024 * 1024)} MiB)",
                )
        except ValueError:
            pass

    # v0.1.179: never buffer a multi-gigabyte migration archive in process RAM.
    # Stream it onto the persistent data filesystem, validate/restore from the path,
    # then remove the temporary upload in all cases.
    upload_dir = ROOT / "data" / "state-import-uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix="state-import-", suffix=".zip", dir=upload_dir, delete=False
        ) as fh:
            tmp_path = Path(fh.name)
            received = 0
            async for chunk in request.stream():
                if not chunk:
                    continue
                received += len(chunk)
                if received > max_bytes:
                    raise HTTPException(
                        413,
                        f"Archive trop volumineuse (> {max_bytes // (1024 * 1024)} MiB)",
                    )
                fh.write(chunk)
            fh.flush()
        # v0.1.182: the restore unzips and compares hundreds of MiB; running it on the
        # event loop froze every other request (GameDeck, UI polling) for its duration.
        result = await run_in_threadpool(import_state_backup, tmp_path, replace=True)
        return {"ok": True, **result}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"Restauration des résultats impossible: {exc}")
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            upload_dir.rmdir()
        except OSError:
            pass


# 0.1.407: the Hydra snapshots API ships with the hydra-sources extension.


@app.get("/api/catalog-audit/sample")
def catalog_audit_sample(per_source: int = Query(default=20, ge=1, le=100)):
    try:
        filename, payload, meta = catalog_audit.build_catalog_sample(per_source=per_source)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Catalogue réuni introuvable : lance « Reconstruire les exports » dans la page Exports.") from exc
    except ValueError as exc:
        raise HTTPException(500, str(exc)) from exc
    return Response(
        content=payload,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
            "X-GSH-Sample-Sources": str(meta["sources"]),
            "X-GSH-Sample-Items": str(meta["sampled_items"]),
            "X-GSH-Catalog-Items": str(meta["total_items"]),
            "X-GSH-Audit-Warnings": str(meta.get("warnings") or 0),
        },
    )


@app.get("/api/media/capabilities")
def media_capabilities(request: Request):
    started = time.perf_counter()
    settings = media_cache.get_settings()
    result = {
        "schema": media_cache.SCHEMA,
        "contractVersion": media_cache.CONTRACT_VERSION,
        "enabled": bool(settings.get("enabled")),
        "public": media_cache._auth_mode() == "none",
        "kinds": ["cover", "background", "artwork", "screenshot"],
        "persistent": True,
        "stats": media_cache.stats(),
    }
    client_activity.log_request(
        request, action="media_capabilities", status_code=200, outcome="ok",
        duration_ms=round((time.perf_counter() - started) * 1000), infer_recent_client=True,
    )
    return result


@app.get("/api/media/games/{game_id:path}")
def media_game(game_id: str, request: Request):
    started = time.perf_counter()
    row = media_cache.game_media(game_id, request_base_url=str(request.base_url).rstrip("/"))
    if row is None:
        client_activity.log_request(
            request, action="media_game", status_code=404, outcome="not_found",
            duration_ms=round((time.perf_counter() - started) * 1000),
            resource_id=game_id, game_id=game_id, infer_recent_client=True,
        )
        raise HTTPException(404, "Médias inconnus pour ce jeu")
    resolved_game_id = str(row.get("canonical_game_id") or game_id)
    counts = f"artworks={len(row.get('artworks') or [])}; screenshots={len(row.get('screenshots') or [])}; cover={1 if row.get('cover') else 0}; background={1 if row.get('background') else 0}"
    if resolved_game_id != game_id:
        counts += f"; alias={game_id}->{resolved_game_id}"

    # v0.1.195: this payload is small but requested repeatedly while scrolling/backtracking.
    # Give browsers/GameDeck a real validator just like catalog + image endpoints.
    response = JSONResponse(row)
    etag = '"' + hashlib.sha256(response.body).hexdigest() + '"'
    headers = {
        "Cache-Control": "public, max-age=30, stale-while-revalidate=300",
        "ETag": etag,
        "X-GSH-Media-Canonical-ID": resolved_game_id,
    }
    inm = str(request.headers.get("if-none-match") or "")
    if inm and (inm.strip() == "*" or any(tag.strip().removeprefix("W/") == etag for tag in inm.split(","))):
        client_activity.log_request(
            request, action="media_game", status_code=304, outcome="not_modified",
            duration_ms=round((time.perf_counter() - started) * 1000),
            resource_id=game_id, game_id=resolved_game_id, game_title=str(row.get("title") or ""),
            bytes_sent=0, resource_bytes=len(response.body), detail=counts, infer_recent_client=True,
        )
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    client_activity.log_request(
        request, action="media_game", status_code=200, outcome="served_alias" if resolved_game_id != game_id else "served",
        duration_ms=round((time.perf_counter() - started) * 1000),
        resource_id=game_id, game_id=resolved_game_id, game_title=str(row.get("title") or ""),
        bytes_sent=len(response.body), resource_bytes=len(response.body), detail=counts, infer_recent_client=True,
    )
    return response


# v0.1.186: cached media come from scraped third-party URLs. Even with a raster-only
# allowlist, never let a response be interpreted as an active document on this origin.
_MEDIA_ASSET_CSP = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"


def _ensure_media_cached(asset_key: str, timeout: float):
    """Call the timeout-aware cache API while remaining compatible with old adapters/tests."""
    try:
        return media_cache.ensure_cached(asset_key, fetch_timeout=timeout)
    except TypeError as exc:
        # Third-party integrations written against <=0.1.193 may wrap ensure_cached
        # without accepting the new optional keyword. Only retry that exact signature
        # mismatch; never mask a real TypeError from inside the cache implementation.
        if "fetch_timeout" not in str(exc) or "unexpected keyword" not in str(exc):
            raise
        return media_cache.ensure_cached(asset_key)


@app.get("/api/media/assets/{asset_key}")
def media_asset(asset_key: str, request: Request):
    started = time.perf_counter()
    if len(asset_key) != 64 or any(c not in "0123456789abcdef" for c in asset_key.casefold()):
        client_activity.log_request(
            request, action="media_asset", status_code=404, outcome="invalid_asset",
            duration_ms=round((time.perf_counter() - started) * 1000),
            resource_id=str(asset_key)[:128], infer_recent_client=True,
        )
        raise HTTPException(404, "Asset média inconnu")
    key = asset_key.casefold()
    ctx = media_cache.asset_activity_context(key)
    context_ms = round((time.perf_counter() - started) * 1000, 2)
    cache_ms = 0.0
    fallback_ms = 0.0
    common = {
        "resource_id": key,
        "target_host": str(ctx.get("source_host") or ""),
        "media_kind": str(ctx.get("media_kind") or ""),
        "game_id": str(ctx.get("game_id") or ""),
        "game_title": str(ctx.get("game_title") or ""),
        "infer_recent_client": True,
    }
    fallback_key = ""
    fallback_ctx: dict[str, Any] = {}
    original_error: BaseException | None = None
    # An HTTP image request may be retried across several alternative CDNs.  Before
    # this change each retry got a fresh 6-second budget (up to 8+4*6 seconds), far
    # beyond a GameDeck/WebView render timeout.  Share one deadline across the chain.
    fetch_budget = media_cache.interactive_fetch_timeout()
    deadline = started + fetch_budget
    try:
        cache_started = time.perf_counter()
        try:
            row = _ensure_media_cached(key, fetch_budget)
        finally:
            cache_ms = round((time.perf_counter() - cache_started) * 1000, 2)
        if not Path(str(row["path"])).is_file():
            # Evicted/replaced between lookup and response: retry only in the
            # remaining budget, not with another full 8 seconds.
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise TimeoutError("Budget média épuisé après éviction")
            row = _ensure_media_cached(key, remaining)
    except KeyError:
        client_activity.log_request(
            request, action="media_asset", status_code=404, outcome="not_found",
            duration_ms=round((time.perf_counter() - started) * 1000), **common,
        )
        raise HTTPException(404, "Asset média inconnu")
    except Exception as exc:
        original_error = exc
        fallback_started = time.perf_counter()
        # A catalogue may contain a flaky source cover plus an IGDB/Steam alternate.
        # Keep GameDeck responsive: after the bounded interactive attempt fails, serve
        # another cover/background of the same canonical game when possible.
        alternatives = media_cache.fallback_asset_keys(key)
        # First try *all* local alternatives. An earlier uncached entry must not
        # prevent later cached entries from serving after the original timeout.
        for alt_key in alternatives:
            try:
                candidate = media_cache.cached_asset_only(alt_key)
                if candidate is not None and Path(str(candidate["path"])).is_file():
                    row = candidate
                    fallback_key = alt_key
                    fallback_ctx = media_cache.asset_activity_context(alt_key)
                    break
            except Exception:
                continue
        if not fallback_key:
            for alt_key in alternatives:
                remaining = deadline - time.perf_counter()
                if remaining <= 0.10:
                    break
                try:
                    candidate = _ensure_media_cached(alt_key, min(6.0, remaining))
                    if Path(str(candidate["path"])).is_file():
                        row = candidate
                        fallback_key = alt_key
                        fallback_ctx = media_cache.asset_activity_context(alt_key)
                        break
                except Exception:
                    continue
        fallback_ms = round((time.perf_counter() - fallback_started) * 1000, 2)
        if not fallback_key:
            error_phase = f"stage=context:{context_ms:.1f}ms,cache:{cache_ms:.1f}ms,fallback:{fallback_ms:.1f}ms"
            if isinstance(exc, ValueError):
                client_activity.log_request(
                    request, action="media_asset", status_code=422, outcome="invalid_media",
                    duration_ms=round((time.perf_counter() - started) * 1000),
                    detail=f"{type(exc).__name__}; {error_phase}", **common,
                )
                raise HTTPException(422, str(exc))
            if isinstance(exc, media_cache.UpstreamMissing):
                # 0.1.378: missing at the source: a definite, cacheable answer, not a 502.
                client_activity.log_request(
                    request, action="media_asset", status_code=404, outcome="source_missing",
                    duration_ms=round((time.perf_counter() - started) * 1000),
                    detail=f"{type(exc).__name__}; {error_phase}", **common,
                )
                raise HTTPException(404, "Image absente à la source", headers={
                    "Cache-Control": "public, max-age=3600", "X-GSH-Error-Code": "media_source_missing",
                    "X-GSH-Retryable": "false"})
            client_activity.log_request(
                request, action="media_asset", status_code=502, outcome="fetch_error",
                duration_ms=round((time.perf_counter() - started) * 1000),
                detail=f"{type(exc).__name__}; {error_phase}", **common,
            )
            raise HTTPException(502, f"Récupération média impossible: {type(exc).__name__}")
    content_type = str(row.get("content_type") or "")
    if not media_cache.servable_content_type(content_type):
        client_activity.log_request(
            request, action="media_asset", status_code=422, outcome="unsupported_media",
            duration_ms=round((time.perf_counter() - started) * 1000),
            cache_status=str(row.get("cache_status") or ""), **common,
        )
        raise HTTPException(422, "Format d'image non accepté")
    path = Path(str(row["path"]))
    # The file name is the SHA-256 of the served bytes: an exact validator even when a
    # refresh or WebP optimisation changed the content behind the same asset key.
    etag = f'"{path.stem}"'
    headers = {
        "Cache-Control": "public, max-age=300, stale-while-revalidate=3600" if fallback_key else "public, max-age=86400, stale-while-revalidate=604800",
        "ETag": etag,
        "X-GSH-Media-Cache": str(row.get("cache_status") or ("stale" if row.get("stale") else "hit")),
        "X-GSH-Media-Optimized": "1" if row.get("optimized") else "0",
        "Content-Security-Policy": _MEDIA_ASSET_CSP,
        "X-Content-Type-Options": "nosniff",
    }
    if fallback_key:
        headers["X-GSH-Media-Fallback"] = fallback_key
    cache_status = str(row.get("cache_status") or ("stale" if row.get("stale") else "hit"))
    detail_parts = [f"associations={int(ctx.get('associations') or 0)}", f"optimized={1 if row.get('optimized') else 0}"]
    total_ms = (time.perf_counter() - started) * 1000
    # Slow cache hits are actionable only if their actual blocking stage is logged.
    # Keep normal activity rows compact and avoid writing per-hit diagnostic files.
    if total_ms >= 200 or str(os.getenv("GSH_MEDIA_TRACE_TIMING", "0")).strip().casefold() in {"1", "true", "yes"}:
        detail_parts.append(f"stage=context:{context_ms:.1f}ms,cache:{cache_ms:.1f}ms,fallback:{fallback_ms:.1f}ms")
        timings = row.get("_gsh_timings_ms") or {}
        for name in ("db_lookup", "file_hit", "touch", "fetch_store"):
            if name in timings:
                detail_parts.append(f"{name}={float(timings[name]):.1f}ms")
    if row.get("width") and row.get("height"):
        detail_parts.append(f"dimensions={int(row['width'])}x{int(row['height'])}")
    if row.get("refresh_error"):
        detail_parts.append(f"refresh_error={str(row['refresh_error'])[:64]}")
    if row.get("coalesced_wait_ms") is not None:
        detail_parts.append(f"coalesced_wait_ms={int(row.get('coalesced_wait_ms') or 0)}")
    if fallback_key:
        detail_parts.append(f"fallback={key[:12]}->{fallback_key[:12]}")
        if original_error is not None:
            detail_parts.append(f"original_error={type(original_error).__name__}")
    inm = str(request.headers.get("if-none-match") or "")
    if inm and (inm.strip() == "*" or any(tag.strip().removeprefix("W/") == etag for tag in inm.split(","))):
        client_activity.log_request(
            request, action="media_asset", status_code=304, outcome="not_modified",
            duration_ms=round((time.perf_counter() - started) * 1000),
            cache_status=cache_status, bytes_sent=0, resource_bytes=int(row.get("size_bytes") or 0),
            detail="; ".join(detail_parts), final_host=str(fallback_ctx.get("source_host") or "") if fallback_key else "", **common,
        )
        return Response(status_code=304, headers=headers)
    size_bytes = int(row.get("size_bytes") or 0)
    client_activity.log_request(
        request, action="media_asset", status_code=200, outcome="served_fallback" if fallback_key else "served",
        duration_ms=round((time.perf_counter() - started) * 1000),
        cache_status=cache_status, bytes_sent=size_bytes, resource_bytes=size_bytes,
        final_host=str(fallback_ctx.get("source_host") or "") if fallback_key else "",
        detail="; ".join(detail_parts), **common,
    )
    return FileResponse(str(path), media_type=content_type, headers=headers)


@app.get("/api/media")
def media_status():
    settings = media_cache.get_settings()
    return {"settings": settings, "advertisement": media_cache.advertisement(settings), "warnings": media_cache.settings_warnings(settings), "stats": media_cache.stats()}


@app.post("/api/media/settings")
def media_settings_save(payload: dict = Body(...)):
    try:
        settings = media_cache.save_settings(payload)
        quota = media_cache.enforce_quota(force=True)
        registry = None
        if settings.get("enabled") and int(media_cache.stats().get("assets") or 0) == 0:
            registry = media_cache.seed_registry_from_index()
        patched = resolver_advertisement.refresh_existing_catalogs()
        return {"ok": True, "settings": settings, "catalogs": patched, "advertisement": media_cache.advertisement(settings), "warnings": media_cache.settings_warnings(settings), "stats": media_cache.stats(), "registry": registry, "quota": quota}
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except (RuntimeError, OSError) as exc:
        raise HTTPException(503, f"Configuration média / mise à jour des catalogues impossible : {exc}")


@app.post("/api/media/prefetch")
def media_prefetch_start(payload: dict = Body(default={})):
    try:
        return {"ok": True, **media_cache.start_prefetch(str(payload.get("mode") or "covers"), int(payload.get("workers") or 0))}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/media/prefetch")
def media_prefetch_status():
    return {"ok": True, **media_cache.prefetch_status()}


@app.post("/api/media/prefetch/cancel")
def media_prefetch_cancel():
    return {"ok": True, **media_cache.cancel_prefetch()}


@app.post("/api/media/cache/prune")
def media_cache_prune():
    return {"ok": True, "quota": media_cache.enforce_quota(force=True), "stats": media_cache.stats()}


@app.delete("/api/media/cache")
def media_cache_clear():
    return {"ok": True, **media_cache.clear_cache(), "stats": media_cache.stats()}


@app.get("/api/exports")
def exports():
    files = []
    root = ROOT / "exports"
    descriptions = {
        "hydra": "Source Hydra classique (titre + version quand fiable)",
        "hydra-enriched": "Source Hydra enrichie (tags visibles dans le titre)",
        "manifest": "Métadonnées structurées complètes par source",
        "unified": "Agrégation de toutes les sources jeux PC",
        "romdeck": "Catalogue ROM/émulation séparé pour ROMDeck",
    }
    if root.exists():
        for p in sorted(root.rglob("*.json")):
            rel = p.relative_to(ROOT)
            parts = rel.parts
            category = parts[1] if len(parts) > 1 else "other"
            files.append({
                "path": str(rel),
                "size": p.stat().st_size,
                "category": category,
                "description": descriptions.get(category, "Export JSON"),
            })
    return files


def _file_cache_headers(path: Path) -> tuple[dict[str, str], str, os.stat_result]:
    st = path.stat()
    # Generated exports are atomically replaced. A weak validator based on exact size
    # + nanosecond mtime is O(1), unlike hashing a 300-500 MiB catalog on every GET.
    etag = f'W/"{st.st_size:x}-{st.st_mtime_ns:x}"'
    headers = {
        "Cache-Control": "private, max-age=0, must-revalidate",
        "ETag": etag,
        "Last-Modified": formatdate(st.st_mtime, usegmt=True),
        "X-Content-Type-Options": "nosniff",
    }
    return headers, etag, st


def _request_file_not_modified(request: Request, *, etag: str, mtime: float) -> bool:
    inm = str(request.headers.get("if-none-match") or "").strip()
    if inm:
        target = etag.removeprefix("W/")
        for raw in inm.split(","):
            tag = raw.strip()
            if tag == "*" or tag.removeprefix("W/") == target:
                return True
        # RFC precedence: If-None-Match present but not matching means IMS is ignored.
        return False
    ims = str(request.headers.get("if-modified-since") or "").strip()
    if not ims:
        return False
    try:
        dt = parsedate_to_datetime(ims)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(mtime) <= int(dt.timestamp())
    except (TypeError, ValueError, OverflowError):
        return False


@app.get("/download/{path:path}")
def download(path: str, request: Request):
    exports_root = (ROOT / "exports").resolve()
    raw = str(path or "").lstrip("/")
    p = (ROOT / raw).resolve()
    # This route exists only for generated exports. Never expose data/app.db, .env,
    # source files or other files under the project root through a crafted path.
    try:
        p.relative_to(exports_root)
    except ValueError:
        raise HTTPException(404)
    if p == exports_root or not p.exists() or not p.is_file():
        raise HTTPException(404)
    from app.services.link_health import exports_current
    if p.suffix in {'.json','.jsonl'} and not exports_current(p):
        return JSONResponse({'code':'link_quality_export_refresh_required','retryable':True,'discoveryPath':'/api/discovery/bootstrap'},status_code=503,headers={'Retry-After':'60','Cache-Control':'no-store'})
    started = time.perf_counter()
    headers, etag, st = _file_cache_headers(p)
    # 0.1.411: the names chosen for sources in the console go out with the file; the file on
    # disk keeps the original names (server rules read them) and every id is unchanged.
    from app.services import source_names
    renamed = source_names.names() if p.suffix in {'.json', '.jsonl'} else {}
    if renamed:
        etag = source_names.tag_etag(etag, source_names.revision())
        headers = {k: v for k, v in headers.items() if k.lower() not in {'etag', 'last-modified', 'content-length'}}
        headers['ETag'] = etag
        headers['Content-Disposition'] = f'attachment; filename="{p.name}"'
        not_modified = bool(request.headers.get("if-none-match")) and _request_file_not_modified(request, etag=etag, mtime=st.st_mtime)
    else:
        not_modified = _request_file_not_modified(request, etag=etag, mtime=st.st_mtime)
    rel = str(p.relative_to(exports_root))
    is_gamedeck_catalog = p.name in {"catalog.json", "catalog.index.json"} and "unified" in p.parts
    if is_gamedeck_catalog:
        status = 304 if not_modified else 200
        client_activity.log_request(
            request, action="catalog_download", status_code=status,
            outcome="not_modified" if not_modified else "served",
            duration_ms=round((time.perf_counter() - started) * 1000),
            resource_id=rel[:256], cache_status="revalidated" if not_modified else "served",
            bytes_sent=0 if not_modified else int(st.st_size), resource_bytes=int(st.st_size),
            detail=rel[:500], infer_recent_client=True,
        )
    if not_modified:
        return Response(status_code=304, headers=headers)
    if renamed:
        from fastapi.responses import StreamingResponse
        return StreamingResponse(source_names.relabel_lines(p, renamed), media_type="application/json", headers=headers)
    return FileResponse(str(p), filename=p.name, headers=headers)


@app.get("/api/self-update")
def self_update_status():
    return self_update.status()


@app.post("/api/self-update/config")
def self_update_config(payload: dict = Body(...)):
    try:
        return {"ok": True, "settings": self_update.save_settings(payload), "status": self_update.status()}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/self-update/use-publisher")
def self_update_use_publisher():
    try:
        return {"ok": True, "settings": self_update.use_publisher_settings(), "status": self_update.status()}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/self-update/check")
def self_update_check():
    try:
        return {"ok": True, **self_update.check_latest()}
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"Vérification Gitea impossible: {exc}")


@app.post("/api/self-update/download")
def self_update_download():
    runtime = runtime_status()
    if int(runtime.get("running_count") or 0) > 0:
        raise HTTPException(409, "Arrête les scans en cours avant de préparer une mise à jour")
    try:
        return self_update.download_and_stage()
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"Téléchargement de mise à jour impossible: {exc}")


@app.post("/api/self-update/apply")
def self_update_apply():
    runtime = runtime_status()
    if int(runtime.get("running_count") or 0) > 0:
        raise HTTPException(409, "Arrête les scans en cours avant d'appliquer une mise à jour")
    try:
        return self_update.apply_staged()
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))


@app.post("/api/self-update/rollback")
def self_update_rollback():
    runtime = runtime_status()
    if int(runtime.get("running_count") or 0) > 0:
        raise HTTPException(409, "Arrête les scans en cours avant un rollback")
    try:
        return self_update.rollback()
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))


@app.get("/api/publisher")
def get_pub():
    cfg = db.get_app_config("publisher", {}) or {}
    safe = dict(cfg)
    if safe.get("token"):
        safe["token"] = "••••••••"
    return safe


def _publisher_target(cfg: dict) -> tuple[str, str]:
    from urllib.parse import urlsplit
    kind = str(cfg.get("kind") or "").strip().lower()
    host = (urlsplit(str(cfg.get("base_url") or "").strip()).netloc or "").lower() if kind != "github" else "api.github.com"
    return kind, host


@app.post("/api/publisher")
def set_pub(payload: dict = Body(...)):
    cur = db.get_app_config("publisher", {}) or {}
    incoming_token = payload.get("token")
    new_token = incoming_token not in (None, "", "••••••••", "********")
    merged = dict(cur)
    for k, v in payload.items():
        if k == "token" and not new_token:
            continue
        merged[k] = v
    # The stored token is only ever sent to the server it was entered for: moving the
    # publisher to another host/provider requires typing the token again. Otherwise a
    # single request could redirect the saved Gitea/GitHub token to any URL.
    if cur.get("token") and not new_token and _publisher_target(merged) != _publisher_target(cur):
        raise HTTPException(400, "Changement de serveur de publication : ressaisis le token pour ce nouveau serveur")
    db.set_app_config("publisher", merged)
    return {"ok": True}


@app.post("/api/publisher/test")
def pub_test():
    cfg = db.get_app_config("publisher", {}) or {}
    try:
        code, text = test_connection(cfg)
        return {"ok": 200 <= code < 300, "status": code, "detail": text[:500]}
    except Exception as exc:
        return {"ok": False, "detail": str(exc)}


@app.post("/api/publish/start")
def publish_start(payload: dict = Body(default={})):
    try:
        return {"ok": True, **start_publish_job(payload.get("files"), rebuild=payload.get("rebuild") is True)}
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    except Exception as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/publish/active")
def publish_active():
    # 0.1.355: publications live in memory and stop with the service; deployments check this first.
    row = active_publish_job()
    return {"ok": True, "active": row is not None, "job": row}


@app.get("/api/publish/status/{job_id}")
def publish_status(job_id: str):
    row = get_publish_job(job_id)
    if not row:
        raise HTTPException(404, "Job de publication inconnu")
    return {"ok": True, **row}


@app.post("/api/publish")
def publish(payload: dict = Body(default={})):
    # Compatibility endpoint kept for API users/schedulers that expect a synchronous
    # response. The browser UI uses /api/publish/start so a reverse-proxy timeout can
    # no longer turn a long Gitea upload into a generic `Load failed`.
    try:
        return publish_export_files(payload.get("files"))
    except Exception as exc:
        raise HTTPException(400, str(exc))

# GameSourceHub v0.1.176 catalog-admin overlay
try:
    from app.catalog_admin_router import router as _catalog_admin_router
    app.include_router(_catalog_admin_router)
except Exception as _catalog_admin_error:
    print(f"[GameSourceHub] catalog-admin disabled: {_catalog_admin_error}")


@app.get('/api/launchers/v1/catalog')
def community_launchers_catalog(request: Request,limit:int=Query(24,ge=1,le=60),offset:int=Query(0,ge=0,le=200000),base_game_id:str=Query('',max_length=256),catalog_revision:str=Query('',max_length=24,pattern='^(|[a-f0-9]{24})$')):
    from app.services import launchers
    return _discovery_read(request,launchers.catalog,limit=limit,offset=offset,base_game_id=base_game_id,catalog_revision=catalog_revision)


@app.get('/api/launchers/v1/launchers/{launcher_id}')
def community_launcher_detail(launcher_id:str,request:Request):
    from app.services import launchers
    try:return _storefront_response(request,launchers.detail(launcher_id))
    except KeyError:raise HTTPException(404,'Client communautaire absent')

from app.human_challenge_router import router as human_challenge_router
app.include_router(human_challenge_router)

# 0.1.407: source extensions (install/export API, then the routes extensions bring).
from app import source_packages
from app.source_packages_router import router as source_packages_router
app.include_router(source_packages_router)
source_packages.attach_app(app)
