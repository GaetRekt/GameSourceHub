"""0.1.342 (ROMDeck GSH-ROM-20261118-78): how a ROM client can obtain each artifact.

``acquisitionRoute.route`` is one of:

- ``direct``: the URL itself is the file (still validated and hashed by the client);
- ``qualified_resolution``: a reviewed resolution contract exists (ROMSFUN, or a hoster
  GameSourceHub resolves itself through its public API or mirror list);
- ``not_automatic``: no automatic path known to GameSourceHub (a person must act, the
  flow belongs to another client, an account is required, or no resolver exists).

It describes routes, never readiness: a qualified resolution may still answer « not
ready » (dead link, empty mirror list) and the client verifies every payload.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from app.services.hoster_registry import entry

CONTRACT_VERSION = 1
# Registry strategies whose free flow GameSourceHub runs itself, with no person and no account.
_SERVER_STRATEGIES = {"public_api", "mirror_list", "html", "redirect_chain", "button_redirect"}
_NOT_AUTOMATIC_REASONS = {"human": "human_step", "client": "client_flow", "client_debrid": "account_or_debrid"}


def server_hoster(host: str) -> dict | None:
    known = entry(host or "")
    if known and known["serverResolves"] and known["strategy"] in _SERVER_STRATEGIES:
        return known
    return None


# Strategies whose URL is a page (button, mirror list, account, person), never the file
# itself; « public_api » and « html » hosts also publish direct file URLs on the same host.
_PAGE_STRATEGIES_EXCLUDED = {"public_api", "html"}


def page_host(url: str) -> dict | None:
    """0.1.343: a registry host whose links are pages, so a source « direct » flag is wrong."""
    parts = urlsplit(str(url or ""))
    known = entry((parts.hostname or "").casefold())
    if known and known["strategy"] == "redirect_chain" and (parts.hostname or "").casefold() != known["domain"] \
            and parts.path.casefold().startswith("/download/"):
        return None  # 0.1.361: the CDN file URL a VikingFile share link redirects to.
    if known and known["strategy"] not in _PAGE_STRATEGIES_EXCLUDED:
        return known
    return None


def acquisition_route(artifact: dict) -> dict:
    url = str(artifact.get("url") or "")
    host = (urlsplit(url).hostname or "").casefold()
    availability = (artifact.get("availability") or {}).get("state")
    if availability in {"unusable_romset_format", "platform_mismatch_suspected", "romset_not_conformant"}:
        return {"contractVersion": CONTRACT_VERSION, "route": "not_automatic", "reason": availability}
    if artifact.get("direct") is True and not artifact.get("requires_resolution") and not page_host(url):
        return {"contractVersion": CONTRACT_VERSION, "route": "direct", "reason": None}
    contract = artifact.get("resolution_contract")
    if isinstance(contract, dict) and contract.get("mode") == "romsfun":
        return {"contractVersion": CONTRACT_VERSION, "route": "qualified_resolution", "reason": None, "mode": "romsfun"}
    known = server_hoster(host)
    if known:
        return {"contractVersion": CONTRACT_VERSION, "route": "qualified_resolution", "reason": None,
                "mode": "hoster", "host": known["domain"], "strategy": known["strategy"]}
    other = entry(host)
    reason = _NOT_AUTOMATIC_REASONS.get(other["owner"], "no_server_resolver") if other else "no_server_resolver"
    return {"contractVersion": CONTRACT_VERSION, "route": "not_automatic", "reason": reason,
            "host": (other or {}).get("domain") or host or None}


def hoster_contract(artifact: dict, route: dict) -> dict:
    """The ROMSFUN-like contract for a hoster GameSourceHub resolves itself."""
    return {"contractVersion": CONTRACT_VERSION, "endpoint": "/api/download-resolver/resolve", "method": "POST",
            "mode": "hoster", "host": route["host"], "strategy": route["strategy"],
            "request": {"url": artifact.get("url"), "mode": "hoster",
                        **({"source": str(artifact["source"])[:96]} if artifact.get("source") else {})},
            "readyField": "download_ready", "fileUrlField": "final_url", "requestField": "download_request",
            "notReadyField": "notReady", "sessionTransferSupported": False,
            "payloadValidationRequired": True, "serverDownloadsPayload": False,
            # 0.1.369 (GSH-ROM-20261122-89): hosts the returned file URL may be on. VikingFile
            # now hands files out from presigned OVH Object Storage URLs.
            **({"fileHostPatterns": FILE_HOST_PATTERNS[route["host"]]} if route.get("host") in FILE_HOST_PATTERNS else {})}


FILE_HOST_PATTERNS = {"vikingfile.com": ["*.vikingfile.com", "*.s3.*.io.cloud.ovh.net"], "buffdrive.com": ["fs*.buffdrive.xyz"]}


