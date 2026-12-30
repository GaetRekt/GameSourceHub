"""Owner-listed link domains and who can resolve them (0.1.305).

The owner asked (15 November 2026) that every domain below be resolvable to a
download link. This registry states, per domain, the strategy actually implemented
and the honest limit when a step needs a human (CAPTCHA), an account/premium or a
debrid service. It is a contract for GameDeck/ROMDeck, not a verification: nothing
here certifies a payload, and no CAPTCHA, wait gate or access control is bypassed.

``owner``:
- ``gamesourcehub``: resolved server-side by /api/download-resolver/resolve.
- ``client_debrid``: needs the user's own debrid key (Real-Debrid, AllDebrid, TorBox,
  Premiumize), stored and used only by the client.
- ``human``: needs a person in the loop (human-challenge widget or the client browser).
"""
from __future__ import annotations

from copy import deepcopy

VERSION = 1

# strategy values:
#   container_human_or_dlc  FileCrypt: DLC decrypt when offered, else human challenge
#   container_browser       PearCrypt Next.js container, Chromium resolver (Astral)
#   shortener_countdown     wait the public countdown then follow one visible same-site step
#   shortener_unverified    family known, live layout not yet verified: interactive verdict
#   mirror_list             public form, list of other hoster links (MultiUp)
#   public_api / html / htmx / form   deterministic free download flows
#   premium_or_debrid       free mode requires CAPTCHA/wait/account; debrid recommended
#   private_unlock_api      only a vendor-private API exists (Hydra's own server)
#   client_decrypt          download is encrypted client-side (MEGA)
#   countdown_form          public countdown waited, then the page's free form (FileKeeper)
#   free_browser_countdown  server browser waits the countdown, presses « Free Download »
#   generic_html_unverified page read for an archive/download link; no host-specific flow
#   unverified_alias        alternative domain the server does not follow
#   no_server_flow          recognised share page, no server flow implemented
_ENTRIES = [
    # Link containers
    # FileCrypt: DLC decrypt when offered, else a challenge. Since 17 November 2026 the
    # server gets HTTP 403 (managed challenge) even with the source's public password, and
    # a person opening it lands on ad redirects and a fake CAPTCHA (GameDeck
    # GD-GSH-FILECRYPT-20261117): a human step, last resort, not a safe route to offer.
    ("filecrypt.cc", "container", "container_human_or_dlc", "human", True),
    ("filecrypt.co", "container", "container_human_or_dlc", "human", True),
    ("pearcrypt.lol", "container", "container_browser", "gamesourcehub", True),
    # Shorteners
    ("zovo.to", "shortener", "shortener_countdown", "gamesourcehub", True),
    # Former Zovo domains: expired and parked (a registrar's « Domain » page), observed 22
    # December 2026. GameSourceHub answers « link_unavailable » for them without any request.
    ("zovo.ink", "shortener", "retired_domain", "gamesourcehub", False),
    ("zovo2.top", "shortener", "retired_domain", "gamesourcehub", False),
    ("shortnest.com", "shortener", "shortener_unverified", "human", False),
    ("zeilink.net", "shortener", "shortener_unverified", "human", False),
    # 0.1.454: link shorteners in front of Ziperto's hosters (ouo.io today, shorte.st domains
    # on older pages). A person confirms on the shortener page; GameSourceHub never opens it.
    ("ouo.io", "shortener", "shortener_unverified", "human", False),
    ("ouo.press", "shortener", "shortener_unverified", "human", False),
    ("sh.st", "shortener", "shortener_unverified", "human", False),
    ("gestyy.com", "shortener", "shortener_unverified", "human", False),
    ("festyy.com", "shortener", "shortener_unverified", "human", False),
    ("destyy.com", "shortener", "shortener_unverified", "human", False),
    # RexaGames /go/ links: a redirect page (disallowed by the site's robots.txt for crawlers),
    # treated like ZeiLink until a person's route is observed.
    ("rexagames.com", "source_page", "shortener_unverified", "human", False),
    # Mirror aggregator
    ("multiup.io", "mirror_list", "mirror_list", "gamesourcehub", True),
    ("multiup.org", "mirror_list", "mirror_list", "gamesourcehub", True),
    # Hosters resolved by GameSourceHub (public flows, Hydra/GameDeck parity)
    ("gofile.io", "hoster", "public_api", "gamesourcehub", True),
    ("pixeldrain.com", "hoster", "public_api", "gamesourcehub", True),
    ("mediafire.com", "hoster", "html", "gamesourcehub", True),
    ("rootz.so", "hoster", "public_api", "gamesourcehub", True),
    # Send (send.now, send.cm redirects there): the page's own free form (no CAPTCHA, no
    # countdown) answers one redirect to the file on dl<N>.usercdn.com, which needs
    # « Referer: https://send.now/ »; size and SHA-256 are read as declared by the page.
    # Observed 22 December 2026.
    ("send.now", "hoster", "public_form", "gamesourcehub", True),
    ("send.cm", "hoster", "public_form", "gamesourcehub", True),
    # Public Google Drive files: the download endpoint, then its « Download anyway » form
    # (virus-scan warning, no CAPTCHA). Private files and exhausted quotas are reported.
    ("drive.google.com", "hoster", "public_form", "gamesourcehub", True),
    # MegaUp: the page (no CAPTCHA) reveals its link after a 2 s countdown, but
    # download.megaup.net answers a Cloudflare managed challenge (« cf-mitigated:
    # challenge »), observed 22 December 2026. Removed files are still detected.
    ("megaup.net", "hoster", "download_step_challenge", "human", False),
    # Challenge-protected since 15 November 2026 (Cloudflare « Just a moment… »)
    # Buzzheavier and MegaDB serve a file only to a visit coming from the source site
    # (redirect to steamrip.com / « Referrer not allowed »), observed 16 November 2026.
    # GameDeck >= rc578 runs that visit itself from the publishing site, without CAPTCHA
    # (GD-GSH-WAW-20261116): a client flow, not a human step.
    # 0.1.366 (ROMDeck GSH-ROM-20261122-86): since 22 November 2026 Buzzheavier answers
    # 403 « cf-mitigated: challenge » (« Just a moment… ») to every client, with or without
    # the source page as Referer (observed from the server and by ROMDeck). A browser that
    # passes the managed challenge itself (GameDeck's console browser) may still go on;
    # a client without one meets a human step.
    ("buzzheavier.com", "hoster", "source_referrer_challenge", "human", False),
    ("bzzhr.to", "hoster", "source_referrer_challenge", "human", False),
    ("megadb.net", "hoster", "source_referrer_required", "client", False),
    # FuckingFast: Cloudflare « Just a moment… » (HTTP 403) from the server and from a
    # home connection, observed 15 and 16 November 2026. The HTMX flow is kept in the
    # resolver and is used again if the challenge is lifted.
    ("fuckingfast.co", "hoster", "challenge_protected", "human", False),
    ("fuckingfast.net", "hoster", "challenge_protected", "human", False),
    # Hosters without an implemented free flow
    ("datanodes.to", "hoster", "private_unlock_api", "client_debrid", False),
    # VikingFile: GameDeck met a verification checkbox in a console browser on 17 November
    # (GD-GSH-VIKING-20261117), but the share link itself answers two plain redirects to
    # the file, observed from the server and by ROMDeck on 21 November 2026
    # (GSH-ROM-20261121-84). GameSourceHub follows them; a page that still shows a
    # checkbox stops the flow as « interactive ».
    ("vikingfile.com", "hoster", "redirect_chain", "gamesourcehub", True),
    # BuffDrive (Romsim, 0.1.371): public page, one download button, 302 to the file on
    # fs<N>.buffdrive.xyz; no CAPTCHA, wait or account observed on 23 November 2026.
    ("buffdrive.com", "hoster", "button_redirect", "gamesourcehub", True),
    # Appnetica: its file address redirects to a cloud.mail.ru public share. Until December
    # 2026 that listing only appeared in a browser (GameDeck GD-GSH-FAMILIES-20261117); since
    # 22 December 2026 GameSourceHub reads it through the share's own public API. A listing
    # it cannot read in full still ends as a browser step, so the step stays possible.
    ("appnetica.com", "hoster", "public_share_browser_fallback", "gamesourcehub", True),
    # cloud.mail.ru public shares (Appnetica's files, observed 22 December 2026): the site's
    # own public listing API names each file and its download address, then every file is
    # probed. An incomplete or unreadable listing stays a browser step.
    ("cloud.mail.ru", "hoster", "public_api", "gamesourcehub", True),
    # AnkerGames: the site's button sends its page session token and, per the site's own
    # code, the verification sits on the download page (HTTP 419 without the page session,
    # observed 17 November 2026). GameSourceHub does not replay the session token.
    ("ankergames.net", "source_page", "source_page_challenge", "human", False),
    # 0.1.454: scene.cat release pages render a Cloudflare Turnstile before the mirror form
    # posts to /download (site's own js/main.js, 28 December 2026).
    ("scene.cat", "source_page", "source_page_challenge", "human", False),
    # Cracked-Games.org: « Download Now » then « Choose your mirror » on the game page.
    ("cracked-games.org", "source_page", "browser_listing", "human", False),
    ("akirabox.to", "hoster", "premium_or_debrid", "client_debrid", False),
    ("ranoz.gg", "hoster", "premium_or_debrid", "client_debrid", False),
    ("bowfile.com", "hoster", "premium_or_debrid", "client_debrid", False),
    ("filemirage.com", "hoster", "premium_or_debrid", "client_debrid", False),
    # Free mode: a form posting to itself after a 60 s countdown, no CAPTCHA (GameDeck
    # GD-GSH-WAIT-20261116). A client may run it; GameSourceHub never posts it.
    ("1fichier.com", "hoster", "wait_gate_form", "client", False),
    # FileDitch: the link answers a download page (hidden fields and one button, no
    # CAPTCHA), not the file; GameDeck >= rc586 presses the button itself
    # (GD-GSH-FAMILIES-20261117). A client flow, not a ready file.
    ("fileditchfiles.me", "hoster", "button_page", "client", False),
    # Same download page on the .st domains (HTML « <!DOCTYPE html> » with ?fdg=1, observed
    # 17 November 2026 on Axekin links the source had marked as direct files).
    ("fileditchfiles.st", "hoster", "button_page", "client", False),
    ("itsfileditchfiles.st", "hoster", "button_page", "client", False),
    ("ddownload.com", "hoster", "premium_or_debrid", "client_debrid", False),
    ("rapidgator.net", "hoster", "premium_or_debrid", "client_debrid", False),
    ("datavaults.co", "hoster", "premium_or_debrid", "client_debrid", False),
    # FileQ: XFileSharing free form behind a Cloudflare Turnstile check (observed 22 November
    # 2026, ROMDeck GSH-ROM-78 follow-up). A person's step; never answered by GameSourceHub.
    ("fileq.net", "hoster", "captcha_form", "human", False),
    # share.zip (NSWpedia, 0.1.367): a 5 s « Preparing » wait, then a Cap proof-of-work check
    # before the download URL is issued (observed in the site's own page code on 22
    # November 2026). A person's step; GameSourceHub only reads the public file name/size.
    ("share.zip", "hoster", "captcha_form", "human", False),
    # 0.1.454: games 4 you release links (CAPTCHA form on g4u.to), GameBounty's FilesYard and
    # DropDrive share pages (CAPTCHA before the file). A person's step, never answered here.
    ("g4u.to", "source_page", "captcha_form", "human", False),
    ("filesyard.com", "hoster", "captcha_form", "human", False),
    ("dropdrive.rip", "hoster", "captcha_form", "human", False),
    # downloadgameps3.net/archives/<id>: list of hoster links shared by dlpsgame, dlxbgame
    # and nswgf (0.1.367). Cloudflare « Just a moment… » (403) to the server, observed 22
    # November 2026: a browser that passes the managed challenge itself reads the list.
    ("downloadgameps3.net", "container", "challenge_protected", "human", False),
    ("mega.nz", "hoster", "client_decrypt", "client_debrid", False),
    # 0.1.461: hosts the resolver already knows (catalogue hoster map and HOSTER_ADAPTERS)
    # but the registry did not list, so they showed as « other domains ». Each label below
    # follows the code path actually run for that host; nothing is newly resolved.
    # Pixeldrain's other official domains: same public API flow as pixeldrain.com.
    ("pixeldrain.net", "hoster", "public_api", "gamesourcehub", True),
    ("pixeldrain.nl", "hoster", "public_api", "gamesourcehub", True),
    ("pixeldrain.biz", "hoster", "public_api", "gamesourcehub", True),
    ("pixeldrain.tech", "hoster", "public_api", "gamesourcehub", True),
    ("pixeldrain.dev", "hoster", "public_api", "gamesourcehub", True),
    ("pixeldra.in", "hoster", "public_api", "gamesourcehub", True),
    # Google Drive's other public file addresses (same file id, same flow).
    ("docs.google.com", "hoster", "public_form", "gamesourcehub", True),
    ("drive.usercontent.google.com", "hoster", "public_form", "gamesourcehub", True),
    # FileKeeper (XFileSharing): the page's countdown (at most 30 s) is waited, then its
    # free form is posted (hoster_flows.resolve_filekeeper). A page asking for a CAPTCHA or
    # a password stops the flow as a human step; nothing is answered.
    ("filekeeper.net", "hoster", "countdown_form", "gamesourcehub", True),
    # Mocha (PearCrypt's target): the share's public JSON API. Folders are not expanded and
    # a password-protected share is reported, never guessed.
    ("mocha.my", "hoster", "public_api", "gamesourcehub", True),
    # Free tiers DODI reaches after Zovo: a cheap page read, then, when it finds nothing,
    # the server's browser waits for the public countdown and presses « Free Download »
    # (free_hoster.FreeDownloadBrowser). A CAPTCHA stops it as a human step. Zovo itself
    # does not forward to file-me.top (plain HTTP, no valid HTTPS certificate, 0.1.403);
    # a link that names it directly goes through the same flow.
    ("swiftuploads.com", "hoster", "free_browser_countdown", "gamesourcehub", True),
    ("up-4ever.net", "hoster", "free_browser_countdown", "gamesourcehub", True),
    ("file-me.top", "hoster", "free_browser_countdown", "gamesourcehub", True),
    # Known hosts without a dedicated flow: the server reads the page once and keeps only an
    # archive-looking or explicit download link (_extract_generic_hoster_candidates). No path
    # specific to these hosts has been checked, so nothing is promised (serverResolves False).
    ("workupload.com", "hoster", "generic_html_unverified", "gamesourcehub", False),
    ("krakenfiles.com", "hoster", "generic_html_unverified", "gamesourcehub", False),
    ("qiwi.gg", "hoster", "generic_html_unverified", "gamesourcehub", False),
    # FileDitch's former domain: page read the same way; links to fileditchfiles.* found on
    # it are kept and then need the client's button step (see fileditchfiles.me).
    ("fileditch.com", "hoster", "generic_html_unverified", "gamesourcehub", False),
    # VikingFile's alternative domain as Hydra lists it. GameSourceHub follows redirects on
    # vikingfile.com only: VikingFile also sends removed files to look-alike domains, so this
    # one is not followed by the server.
    ("vik1ngfile.site", "hoster", "unverified_alias", "human", False),
    # Yandex Disk public shares: recognised as share pages, but no server flow is
    # implemented; the page is for a person in a browser.
    ("disk.yandex.ru", "hoster", "no_server_flow", "human", False),
    ("yadi.sk", "hoster", "no_server_flow", "human", False),
]

DEBRID_SERVICES = {
    # Real-Debrid/AllDebrid hoster-link calls are those used by Hydra; TorBox/Premiumize
    # hoster-link calls come from their public docs (Hydra uses them for torrents only).
    # Endpoints as used by Hydra (hydralauncher/hydra@ff952e2, src/main/services/download).
    "real-debrid": {"base": "https://api.real-debrid.com/rest/1.0", "unrestrict": "POST /unrestrict/link (link=)", "hosts": "GET /hosts/domains", "auth": "Bearer user token", "hosterLinkFlowSeenInHydra": True},
    "alldebrid": {"base": "https://api.alldebrid.com/v4", "unrestrict": "GET /link/unlock?link=&agent=&apikey=", "hosts": "GET /hosts/domains", "auth": "apikey + agent", "hosterLinkFlowSeenInHydra": True},
    "torbox": {"base": "https://api.torbox.app/v1/api", "unrestrict": "POST /webdl/createwebdownload then GET /webdl/requestdl", "auth": "Bearer user token", "hosterLinkFlowSeenInHydra": False},
    "premiumize": {"base": "https://www.premiumize.me/api", "unrestrict": "POST /transfer/directdl (src=)", "auth": "apikey", "hosterLinkFlowSeenInHydra": False},
}


def registry() -> dict:
    return {
        "hosterRegistryVersion": VERSION,
        "hosterRegistryMeaning": "resolution_owner_and_limits_not_payload_verification",
        "captchaBypass": False,
        "domains": [{"domain": d, "family": f, "strategy": s, "owner": o, "serverResolves": r}
                    for d, f, s, o, r in _ENTRIES],
        "debridServices": deepcopy(DEBRID_SERVICES),
        "debridKeyOwner": "client",
        "debridKeyAcceptedByServer": False,
    }


# 0.1.341 (GameDeck GD-GSH-WAW-20261117): what a person actually meets on these hosts,
# as observed by a client in a real browser. Descriptive only: GameSourceHub never
# presses these buttons nor answers the challenge.
HUMAN_ROUTES = {
    "ankergames.net": {
        "challenge": "managed_challenge", "challengeProvider": "cloudflare",
        "stepsBefore": [{"action": "button", "label": "Download"},
                        {"action": "button", "label": "Direct"}],
        "challengePage": "« Ready! » page, checkbox « Vérifiez que vous êtes humain »",
        "accountOnlyAlternatives": ["torrent"],
        "observedBy": "GameDeck GD-GSH-WAW-20261117", "observedAt": "2026-11-17",
    },
    "filecrypt.cc": {
        "challenge": "container_captcha", "challengeProvider": "cutcaptcha",
        "stepsBefore": [],
        "challengePage": "« Vérification de sécurité — Je suis humain »",
        "note": "advertising scripts redirect the page; the real page appears once they are refused",
        "observedBy": "GameDeck GD-GSH-WAW-20261117", "observedAt": "2026-11-17",
    },
}
HUMAN_ROUTES["filecrypt.co"] = HUMAN_ROUTES["filecrypt.cc"]


def human_route(host: str) -> dict | None:
    host = str(host or "").casefold().rstrip(".").removeprefix("www.")
    for d, route in HUMAN_ROUTES.items():
        if host == d or host.endswith("." + d):
            return {"contractVersion": 1, "host": d, **deepcopy(route)}
    return None


# 0.1.333: hosts where a person meets advertising redirects or fake CAPTCHAs; methods on
# them are offered after every other method and never as the companion-device route.
PERSON_ROUTE_UNSAFE = {
    "filecrypt.cc": "ad_redirects_and_fake_captcha_observed",
    "filecrypt.co": "ad_redirects_and_fake_captcha_observed",
}


def person_route_unsafe(host: str) -> str | None:
    host = str(host or "").casefold().rstrip(".").removeprefix("www.")
    for d, reason in PERSON_ROUTE_UNSAFE.items():
        if host == d or host.endswith("." + d):
            return reason
    return None


def entry(host: str) -> dict | None:
    host = str(host or "").casefold().rstrip(".").removeprefix("www.")
    for d, f, s, o, r in _ENTRIES:
        if host == d or host.endswith("." + d):
            return {"domain": d, "family": f, "strategy": s, "owner": o, "serverResolves": r}
    return None
