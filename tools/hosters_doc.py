"""Write docs/HEBERGEURS.md (French) and docs/HEBERGEURS.en.md (English) from the hoster registry
(app/services/hoster_registry.py).

    python tools/hosters_doc.py            # rewrite both pages
    python tools/hosters_doc.py --check    # fail when a page is out of date

The registry is the contract GameDeck and ROMDeck read; these pages only explain it.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services import hoster_registry  # noqa: E402

TARGETS = {'fr': ROOT / 'docs' / 'HEBERGEURS.md', 'en': ROOT / 'docs' / 'HEBERGEURS.en.md'}

OWNERS = {
    'fr': {
        'gamesourcehub': ('Résolu par GameSourceHub', 'Le serveur suit le parcours public et rend un lien de téléchargement direct (`/api/download-resolver/resolve`).'),
        'gamesourcehub_attempt': ('Tenté par GameSourceHub', 'Le serveur lit la page mais aucun parcours propre à l’hébergeur n’est vérifié : il rend un lien seulement s’il en trouve un, sans le promettre.'),
        'client': ('Résolu par le client', 'Parcours public sans CAPTCHA, mais lié au client (attente, bouton, visite depuis le site de la source) : GameDeck ou ROMDeck le fait lui-même.'),
        'human': ('Étape humaine', 'Une personne doit agir (CAPTCHA, case à cocher, vérification du site) dans un navigateur ; GameSourceHub ne la contourne pas.'),
        'client_debrid': ('Non géré', 'Pas de parcours gratuit automatisable (compte premium, téléchargement chiffré, API privée). GameSourceHub ne s’en charge pas : ces liens ne fonctionnent qu’avec un compte de l’hébergeur ou un service tiers configuré dans le client.'),
    },
    'en': {
        'gamesourcehub': ('Resolved by GameSourceHub', 'The server follows the public path and returns a direct download link (`/api/download-resolver/resolve`).'),
        'gamesourcehub_attempt': ('Attempted by GameSourceHub', 'The server reads the page but no path specific to the host is checked: it returns a link only when it finds one, without promising it.'),
        'client': ('Resolved by the client', 'Public path without CAPTCHA, but tied to the client (wait, button, visit from the source’s site): GameDeck or ROMDeck does it.'),
        'human': ('Human step', 'A person must act (CAPTCHA, checkbox, site check) in a browser; GameSourceHub does not get around it.'),
        'client_debrid': ('Not handled', 'No free path that can be automated (premium account, encrypted download, private API). GameSourceHub does not handle it: these links only work with a host account or a third-party service set up in the client.'),
    },
}
STRATEGIES = {
    'fr': {
        'container_human_or_dlc': 'conteneur : fichier DLC déchiffré quand le conteneur le propose, sinon étape humaine',
        'container_browser': 'conteneur ouvert dans le navigateur du serveur',
        'shortener_countdown': 'raccourcisseur : attente publique puis une étape visible du même site',
        'shortener_unverified': 'raccourcisseur connu dont le parcours actuel n’est pas vérifié',
        'mirror_list': 'liste publique de miroirs, chacun suivi comme un hébergeur',
        'public_api': 'API publique de l’hébergeur',
        'html': 'page publique lue par le serveur',
        'redirect_chain': 'suite de redirections vers le fichier',
        'button_redirect': 'un bouton public puis une redirection vers le fichier',
        'source_referrer_challenge': 'n’accepte que les visites venant du site de la source, derrière une vérification Cloudflare',
        'source_referrer_required': 'n’accepte que les visites venant du site de la source',
        'challenge_protected': 'vérification « Just a moment… » (Cloudflare) devant toute page',
        'private_unlock_api': 'seule une API privée débloque le fichier',
        'browser_listing': 'liste des fichiers visible seulement dans un navigateur',
        'source_page_challenge': 'vérification sur la page de téléchargement du site',
        'premium_or_debrid': 'mode gratuit avec CAPTCHA, attente ou compte',
        'wait_gate_form': 'formulaire après une attente de 60 s, sans CAPTCHA',
        'button_page': 'page de téléchargement avec un bouton, sans CAPTCHA',
        'captcha_form': 'formulaire protégé par un CAPTCHA ou une preuve de travail',
        'client_decrypt': 'fichier chiffré, déchiffré par le client de l’hébergeur',
        'public_form': 'formulaire public de la page (sans CAPTCHA), puis le fichier',
        'download_step_challenge': 'page publique, mais l’étape de téléchargement est derrière une vérification Cloudflare',
        'retired_domain': 'domaine retiré (expiré, parqué) : le lien est annoncé indisponible, sans aucune requête',
        'public_share_browser_fallback': 'redirige vers un partage public lu par son API ; une liste illisible reste une étape dans un navigateur',
        'countdown_form': 'attente publique de la page (30 s au plus), puis son formulaire gratuit ; un CAPTCHA ou un mot de passe arrête le parcours',
        'free_browser_countdown': 'le navigateur du serveur attend le compte à rebours public et clique sur « Free Download » ; un CAPTCHA arrête le parcours',
        'generic_html_unverified': 'page lue une fois à la recherche d’un lien d’archive ou de téléchargement ; aucun parcours propre à cet hébergeur n’est vérifié',
        'unverified_alias': 'autre domaine de l’hébergeur, que le serveur ne suit pas (l’hébergeur renvoie aussi les fichiers supprimés vers des domaines semblables)',
        'no_server_flow': 'page de partage reconnue, sans parcours côté serveur : elle s’ouvre dans un navigateur',
    },
    'en': {
        'container_human_or_dlc': 'container: DLC file decrypted when the container offers it, otherwise a human step',
        'container_browser': 'container opened in the server’s browser',
        'shortener_countdown': 'link shortener: public wait, then one visible step on the same site',
        'shortener_unverified': 'known link shortener whose current path is not checked',
        'mirror_list': 'public mirror list, each mirror followed as a host',
        'public_api': 'the host’s public API',
        'html': 'public page read by the server',
        'redirect_chain': 'chain of redirects to the file',
        'button_redirect': 'one public button, then a redirect to the file',
        'source_referrer_challenge': 'only accepts visits coming from the source’s site, behind a Cloudflare check',
        'source_referrer_required': 'only accepts visits coming from the source’s site',
        'challenge_protected': '"Just a moment…" check (Cloudflare) in front of every page',
        'private_unlock_api': 'only a private API unlocks the file',
        'browser_listing': 'file list only visible in a browser',
        'source_page_challenge': 'check on the site’s download page',
        'premium_or_debrid': 'free mode with CAPTCHA, wait or account',
        'wait_gate_form': 'form after a 60 s wait, without CAPTCHA',
        'button_page': 'download page with a button, without CAPTCHA',
        'captcha_form': 'form protected by a CAPTCHA or a proof of work',
        'client_decrypt': 'encrypted file, decrypted by the host’s client',
        'public_form': 'the page’s public form (no CAPTCHA), then the file',
        'download_step_challenge': 'public page, but the download step sits behind a Cloudflare check',
        'retired_domain': 'retired domain (expired, parked): the link is reported unavailable, without any request',
        'public_share_browser_fallback': 'redirects to a public share read through its API; an unreadable listing stays a browser step',
        'countdown_form': 'the page’s public wait (30 s at most), then its free form; a CAPTCHA or a password stops the path',
        'free_browser_countdown': 'the server’s browser waits for the public countdown and clicks "Free Download"; a CAPTCHA stops the path',
        'generic_html_unverified': 'page read once for an archive or download link; no path specific to this host is checked',
        'unverified_alias': 'another domain of the host, not followed by the server (the host also sends removed files to look-alike domains)',
        'no_server_flow': 'recognised share page, no server-side path: it opens in a browser',
    },
}
FAMILIES = {
    'fr': {'hoster': 'Hébergeur', 'container': 'Conteneur', 'shortener': 'Raccourcisseur', 'mirror_list': 'Miroirs', 'source_page': 'Page de site'},
    'en': {'hoster': 'Host', 'container': 'Container', 'shortener': 'Link shortener', 'mirror_list': 'Mirrors', 'source_page': 'Site page'},
}
TEXT = {
    'fr': {
        'title': '# Hébergeurs de liens',
        'nav': '**Français** · [English](HEBERGEURS.en.md) · [Sommaire](README.md) · [API clients](CLIENT_API.md)',
        'intro': ['Ce que GameSourceHub fait de chaque domaine de lien qu’il rencontre. La page est générée depuis le',
                  'registre `app/services/hoster_registry.py` (`python tools/hosters_doc.py`), celui que GameDeck et',
                  'ROMDeck lisent dans les capacités (`hosterRegistry`). Elle décrit qui résout un lien et où le parcours',
                  's’arrête ; elle ne certifie aucun fichier. **Aucun CAPTCHA, attente ou contrôle d’accès n’est',
                  'contourné**, et le serveur n’utilise aucun compte d’hébergeur ni service de débridage.'],
        'who': '## Qui fait quoi', 'summary_head': '| Statut | Signification | Domaines |', 'table_head': '| Domaine | Type | Parcours |',
        'tail': ['## Les autres domaines', '',
                 'Un domaine absent du registre est traité comme un lien ordinaire : GameSourceHub vérifie que',
                 'l’adresse est publique (pas de réseau local), suit au plus quelques redirections et regarde si la',
                 'réponse est un fichier. Une page HTML n’est jamais annoncée comme un téléchargement prêt. Un lien',
                 '`magnet:` est transmis tel quel au client (BitTorrent).', '',
                 '## Liens morts', '',
                 'Chaque lien a un état de santé (`/api/link-health/status`) : vérifié, inconnu, mort. GameDeck et',
                 'ROMDeck signalent un lien mort (`POST /api/link-reports`) ; GameSourceHub le revérifie et relit la page',
                 'de la source avant de le retirer des catalogues.'],
    },
    'en': {
        'title': '# Link hosts',
        'nav': '[Français](HEBERGEURS.md) · **English** · [Contents](README.en.md) · [Client API](CLIENT_API.en.md)',
        'intro': ['What GameSourceHub does with each link domain it meets. The page is generated from the registry',
                  '`app/services/hoster_registry.py` (`python tools/hosters_doc.py`), the one GameDeck and ROMDeck read',
                  'in the capabilities (`hosterRegistry`). It describes who resolves a link and where the path stops;',
                  'it certifies no file. **No CAPTCHA, wait or access control is bypassed**, and the server uses no',
                  'host account or debrid service.'],
        'who': '## Who does what', 'summary_head': '| Status | Meaning | Domains |', 'table_head': '| Domain | Type | Path |',
        'tail': ['## Other domains', '',
                 'A domain missing from the registry is treated as an ordinary link: GameSourceHub checks that the',
                 'address is public (no local network), follows a few redirects at most and looks whether the response',
                 'is a file. An HTML page is never announced as a ready download. A `magnet:` link is passed to the',
                 'client as it is (BitTorrent).', '',
                 '## Dead links', '',
                 'Each link has a health state (`/api/link-health/status`): checked, unknown, dead. GameDeck and',
                 'ROMDeck report a dead link (`POST /api/link-reports`); GameSourceHub checks it again and reads the',
                 'source’s page again before removing it from the catalogues.'],
    },
}


def _bucket(row: dict) -> str:
    """Owner shown in the pages; « attempted » hosts get their own section."""
    if row['owner'] == 'gamesourcehub' and row['strategy'] == 'generic_html_unverified':
        return 'gamesourcehub_attempt'
    return row['owner']


def render(lang: str = 'fr') -> str:
    rows = hoster_registry.registry()['domains']
    text, owners = TEXT[lang], OWNERS[lang]
    lines = [text['title'], '', text['nav'], '', *text['intro'], '',
             text['who'], '', text['summary_head'], '|---|---|---|']
    for owner, (label, meaning) in owners.items():
        lines.append(f'| {label} | {meaning} | {sum(1 for r in rows if _bucket(r) == owner)} |')
    for owner, (label, meaning) in owners.items():
        selected = [r for r in rows if _bucket(r) == owner]
        if not selected:
            continue
        lines += ['', f'## {label}', '', meaning, '', text['table_head'], '|---|---|---|']
        for r in sorted(selected, key=lambda r: (r['family'], r['domain'])):
            family = FAMILIES[lang].get(r['family'], r['family'])
            lines.append(f'| `{r["domain"]}` | {family} | {STRATEGIES[lang].get(r["strategy"], r["strategy"])} |')
    lines += ['', *text['tail'], '']
    return '\n'.join(lines)


if __name__ == '__main__':
    stale = [str(path.relative_to(ROOT)) for lang, path in TARGETS.items()
             if not path.is_file() or path.read_text(encoding='utf-8') != render(lang)]
    if '--check' in sys.argv:
        sys.exit(0 if not stale else f'pas à jour / out of date: {", ".join(stale)} — python tools/hosters_doc.py')
    for lang, path in TARGETS.items():
        path.write_text(render(lang), encoding='utf-8')
        print(path, len(render(lang).splitlines()), 'lines')
