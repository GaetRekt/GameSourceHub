from __future__ import annotations

from pathlib import Path
from typing import Any
import ipaddress
import os
import re
import sqlite3
from urllib.parse import urlsplit, urlunsplit

from app import db

from app.paths import state_root

SCHEMA = "gamesourcehub-catalog-set-v1"
CONTRACT_VERSION = 1
CONFIG_KEY = "gamedeck_federated_catalogs"
MAX_SECONDARY_CATALOGS = 10
_ALLOWED_CATALOG_TYPES = frozenset({"manifest", "hydra"})


def _safe_catalog_url(value: Any) -> str:
    """Validate metadata-only links before publishing them to untrusted clients.

    URLs are never fetched by this module. GameDeck will offer them to the owner for
    explicit consent; keep credentials and private literal IPs out of public exports.
    """
    if not isinstance(value, str) or not (1 <= len(value) <= 2048):
        raise ValueError("URL secondaire manquante ou trop longue")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in value):
        raise ValueError("L'URL d'un catalogue ne peut pas contenir d'espace ni de caractère de contrôle")
    try:
        parsed = urlsplit(value)
        if parsed.scheme.casefold() != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError("Chaque catalogue secondaire doit avoir une URL HTTPS absolue sans identifiants")
        if parsed.query or parsed.fragment:
            raise ValueError("Une URL secondaire ne doit pas contenir de jeton, query-string ou fragment")
        hostname = parsed.hostname.casefold()
        if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
            raise ValueError("Une adresse locale n'est pas publiable dans un catalogue partagé")
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError("Une adresse IP privée/réservée n'est pas publiable")
        # Reject deceptive URL spellings and malformed IPv6 ports before persisting.
        _ = parsed.port
        if not re.fullmatch(r"[A-Za-z0-9.\-]+", hostname) and address is None:
            raise ValueError("Nom d'hôte du catalogue invalide")
        netloc = parsed.netloc.lower()
        return urlunsplit(("https", netloc, parsed.path or "/", "", ""))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("URL secondaire invalide") from exc


def normalize_secondary_catalogs(value: Any) -> list[dict[str, str]]:
    """Strict bounded configuration matching GameDeck rc415 catalog federation."""
    if not isinstance(value, list) or len(value) > MAX_SECONDARY_CATALOGS:
        raise ValueError(f"Fournis une liste de 0 à {MAX_SECONDARY_CATALOGS} catalogues secondaires")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for position, raw in enumerate(value, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"Catalogue secondaire #{position} : objet attendu")
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80 or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            raise ValueError(f"Catalogue secondaire #{position} : nom invalide (1–80 caractères)")
        kind = str(raw.get("type") or "manifest").strip().lower()
        if kind not in _ALLOWED_CATALOG_TYPES:
            raise ValueError(f"Catalogue secondaire #{position} : type manifest ou hydra attendu")
        url = _safe_catalog_url(raw.get("url") or raw.get("href"))
        path=urlsplit(url).path.lower()
        if path in {'','/'} or path.endswith(('.html','.htm')):
            raise ValueError("Une source importable doit pointer vers un catalogue JSON explicite, pas une page de présentation")
        if url in seen:
            raise ValueError(f"Catalogue secondaire #{position} : URL dupliquée")
        seen.add(url)
        result.append({"name": name.strip(), "type": kind, "url": url})
    return result


def secondary_catalogs() -> list[dict[str, str]]:
    """Never fail a GameSource export because stored optional suggestions are invalid."""
    try:
        stored = db.get_app_config(CONFIG_KEY, [])
        if not isinstance(stored,list) or len(stored)>MAX_SECONDARY_CATALOGS:return []
        result=[];seen=set()
        for raw in stored:
            try:entry=normalize_secondary_catalogs([raw])[0]
            except (ValueError,TypeError):continue
            if entry['url'] not in seen:result.append(entry);seen.add(entry['url'])
        return result
    except (ValueError, TypeError, RuntimeError, sqlite3.Error, OSError):
        return []


def save_secondary_catalogs(value: Any) -> list[dict[str, str]]:
    normalized = normalize_secondary_catalogs(value)
    db.set_app_config(CONFIG_KEY, normalized)
    return normalized



def storefront_advertisement() -> dict[str, Any] | None:
    """Advertise a self-hosted, opt-in read-only storefront without leaking secrets.

    The public URL may be set independently, or reused from a configured media
    service. Publicly advertised URLs must be HTTPS and global. This metadata
    is used only by GameDeck builds that explicitly implement discovery.
    """
    if os.getenv("GSH_AUTH_TOKEN", "").strip() and os.getenv("GSH_PUBLIC_DISCOVERY", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    base = os.getenv('GSH_DISCOVERY_PUBLIC_URL', '').strip().rstrip('/')
    if not base:
        try:
            from app.services import media_cache
            media = media_cache.get_settings()
            base = str(media.get('base_url') or '').rstrip('/') if media.get('enabled') else ''
        except Exception:
            base = ''
    if not base:
        return None
    try:
        base = _safe_catalog_url(base + '/').rstrip('/')
    except ValueError:
        return None
    return {
        'schema': 'gamesourcehub-storefront-v1',
        'contractVersion': 1, 'baseUrl': base,
        'capabilitiesUrl': base + '/api/discovery/capabilities',
        'homeUrl': base + '/api/discovery/home',
        'gamesUrl': base + '/api/discovery/games',
        'cardsUrl': base + '/api/discovery/cards',
        'detailUrlTemplate': base + '/api/discovery/games/{canonical_game_id}',
        'revisionUrl': base + '/api/discovery/revision',
        'facetsUrl': base + '/api/discovery/facets',
        'categoriesUrl': base + '/api/discovery/categories',
        'recommendationsUrl': base + '/api/discovery/recommendations',
        'metadataUrl': base + '/api/discovery/metadata',
        'metadataBatchMax': 100, 'cardsBatchMax': 100,
        'similarUrlTemplate': base + '/api/discovery/games/{canonical_game_id}/similar',
        'requiresLibraryImport': False, 'imagesOnDemand': True,
        'supportsCatalogFreeBrowse': True, 'fullCatalogOnDemand': True,
        'supportsCatalogFreeInstall': True,
        'bootstrapUrl': base + '/api/discovery/bootstrap',
        'collectionsUrl': base + '/api/discovery/collections',
        'releasesUrlTemplate': base + '/api/discovery/games/{canonical_game_id}/releases',
        'downloadsUrlTemplate': base + '/api/store-downloads/releases/{release_id}',
        'downloadAccessSeparateFromDiscovery': True,
        'supportsCategoryFallbacks': True,
        'auth': {'mode': 'none', 'credentialsInCatalog': False},
        # 0.1.311: one catalogue header is enough to reach every store service.
        'resolverCapabilitiesUrl': base + '/api/download-resolver/capabilities',
        'linkQualityFixtureUrl': base + '/api/discovery/fixtures/link-quality',
        'romStore': {
            'bootstrapUrl': base + '/api/rom-discovery/bootstrap',
            'gamesUrl': base + '/api/rom-discovery/games',
            'facetsUrl': base + '/api/rom-discovery/facets',
            'detailUrlTemplate': base + '/api/rom-discovery/games/{canonical_game_id}',
            'releasesUrlTemplate': base + '/api/rom-discovery/games/{canonical_game_id}/releases',
            'downloadsUrlTemplate': base + '/api/rom-store-downloads/releases/{release_id}',
            'systemAssetsUrl': base + '/api/rom-discovery/system-assets',
            'systemAssetUrlTemplate': base + '/api/rom-discovery/system-assets/{requirement_id}',
            'systemEmulatorsUrl': base + '/api/rom-discovery/system-emulators',
        },
    }


def catalog_set(role: str) -> dict[str, Any]:
    """Portable sibling-resource discovery for one unified catalogue.

    All href values are deliberately relative to the document the client opened.
    The same published JSON therefore works on Gitea raw, GitHub raw, a CDN, or
    GameSourceHub's own /download route without storing a second public base URL.
    """
    normalized = "index" if str(role or "").casefold() == "index" else "catalog"
    result = {
        "schema": SCHEMA,
        "contractVersion": CONTRACT_VERSION,
        "set": "unified-pc",
        "role": normalized,
        "resolveRelativeTo": "document",
        "resources": {
            "catalog": {
                "href": "catalog.json",
                "schema": "gamesourcehub-manifest-v1",
                "purpose": "full_metadata",
            },
            "index": {
                "href": "catalog.index.json",
                "schema": "gamesourcehub-index-v1",
                "purpose": "compact_index",
            },
            "hydra": {
                "href": "hydra.json",
                "purpose": "hydra_compat",
            },
            "hydraEnriched": {
                "href": "hydra-enriched.json",
                "purpose": "hydra_enriched",
            },
        },
        # GameDeck can accept either catalog.json or catalog.index.json as the single
        # configured entrypoint, then fetch the complementary structured resource.
        # Hydra resources are discoverable but intentionally not auto-loaded because
        # they duplicate releases already present in the structured catalogues.
        "gameDeck": {
            "bootstrap": True,
            "autoLoad": ["catalog", "index"],
            "preferredIndex": "index",
            "metadataSource": "catalog",
        },
    }
    # 0.1.414: owner's decision, every game GameSourceHub supplies is legitimate for GameDeck as
    # for ROMDeck. Declared in the header (patched at start-up without a rebuild) and on each row.
    from app.services.provider_certification import catalogue_declaration
    result["providerCertification"] = catalogue_declaration()
    storefront = storefront_advertisement()
    if storefront:
        result['gameDeck']['storefront'] = storefront
    linked = secondary_catalogs()
    if linked:
        # GameDeck rc415 reads this name natively, with a confirm-before-import UI.
        # Never put these links in autoLoad: they are suggestions, not new sources.
        result["additionalCatalogs"] = linked
    return result


def _role_for(raw: dict[str, Any], path: Path | None = None) -> str:
    schema = str(raw.get("schema") or "").casefold()
    if schema == "gamesourcehub-index-v1":
        return "index"
    if path is not None and path.name == "catalog.index.json":
        return "index"
    return "catalog"


def apply_to_catalog_object(raw: dict[str, Any], *, role: str | None = None, path: Path | None = None) -> bool:
    block = catalog_set(role or _role_for(raw, path))
    before = raw.get("catalogSet")
    raw["catalogSet"] = block
    return before != block


def refresh_existing_catalogs() -> dict[str, Any]:
    """Patch existing structured unified catalogues without rebuilding releases.

    v0.1.164: also brings ``runtimeResolver`` in line with the current settings (e.g. a
    new ``GSH_RESOLVER_PUBLIC_URL`` after a container restart). Checked from the file
    tail: an up-to-date start-up no longer parses the catalogues at all.
    """
    from app.services.exporter import refresh_unified_catalog_headers

    root = state_root()
    targets = [
        (root / "exports" / "unified" / "catalog.json", "catalog"),
        (root / "exports" / "unified" / "catalog.index.json", "index"),
        (root / "data" / "unified" / "catalog.json", "catalog"),
    ]
    return refresh_unified_catalog_headers(targets, root=root)
