"""Source d’exemple : un flux JSON public.

Format lu (une page HTTPS ou un fichier statique)::

    {"games": [
      {"title": "Mon jeu", "version": "1.2", "page": "https://exemple.org/mon-jeu",
       "platforms": ["windows"],
       "links": [{"url": "https://exemple.org/mon-jeu-1.2.zip", "label": "Jeu complet", "size": "1.4 GB"}]}
    ]}

Chaque jeu devient un ``CatalogItem``. GameSourceHub se charge du reste : regroupement par
jeu, identité IGDB/Steam, jaquettes, état des liens, catalogues publiés.
"""
from __future__ import annotations

import requests

from app import __version__
from app.catalog import CatalogItem, DownloadURI
from app.plugins.base import FieldSpec, SourcePlugin
from app.plugins.community_base import public_url
from app.plugins.sdk import size_bytes

MAX_GAMES = 50_000


class JsonFeedSource(SourcePlugin):
    slug = 'example-json-feed'            # identifiant stable : il nomme les réglages et les exports
    name = 'Exemple : flux JSON'          # nom affiché et écrit dans chaque version (« source »)
    description = 'Lit un fichier JSON public de jeux et de liens (format décrit dans docs/SOURCES.md).'
    domain = 'game'                       # 'game' pour les jeux PC (GameDeck), 'rom' pour les consoles (ROMDeck)
    # Chaque lecture rend le flux entier : un scan « incrémental » le relit aussi en entier.
    authoritative_snapshot = True
    incremental_label = 'Actualiser'
    fields = [
        FieldSpec('feed_url', 'URL du flux JSON', default='', help='Adresse HTTPS publique du fichier.'),
        FieldSpec('max_items', 'Limite de test (0 = tout)', kind='number', default=0, minimum=0, maximum=MAX_GAMES, step=1),
    ]

    def __init__(self, config, log):
        super().__init__(config, log)
        self.session = requests.Session()
        self.session.headers['User-Agent'] = f'GameSourceHub/{__version__} example-json-feed'

    def scan(self, mode='incremental', options=None):
        url = str(self.config.get('feed_url') or '').strip()
        if not url.startswith('https://') or not public_url(url):
            raise ValueError('Réglage « URL du flux JSON » : adresse HTTPS publique requise')
        self.check_cancelled()                 # arrête proprement si l’utilisateur annule le job
        self.log(f'Lecture de {url}')
        try:
            response = self.session.get(url, timeout=30)
            response.raise_for_status()
            games = response.json().get('games')
        finally:
            self.session.close()
        if not isinstance(games, list):
            raise RuntimeError('Flux JSON : liste « games » absente')
        limit = int(self.config.get('max_items') or 0)
        items = []
        for game in games[:MAX_GAMES]:
            item = self.item(game)
            if item:
                items.append(item)
            if limit and len(items) >= limit:
                break
        self.diag('discovery_summary', status='ok', announced=len(games), kept=len(items), mode=mode)
        self.log(f'{len(items)} jeu(x) retenu(s) sur {len(games)}')
        return items

    def item(self, game) -> CatalogItem | None:
        if not isinstance(game, dict) or not str(game.get('title') or '').strip():
            return None
        page = str(game.get('page') or '')
        uris = []
        for link in game.get('links') or []:
            if not isinstance(link, dict) or not public_url(str(link.get('url') or '')):
                continue
            label = str(link.get('label') or '')
            uris.append(DownloadURI.from_url(link['url'], label=label or None,
                                             size_bytes=size_bytes(str(link.get('size') or '')),
                                             package_type='full_game'))
        if not uris:
            return None                         # une version sans lien n’est pas publiée
        return CatalogItem(source=self.name, title=str(game['title']).strip(), page_url=page if public_url(page) else '',
                           uris=uris, version=str(game.get('version') or '').strip() or None,
                           size_bytes=uris[0].size_bytes,
                           platforms=[p for p in game.get('platforms') or [] if p in {'windows', 'linux', 'macos'}])
