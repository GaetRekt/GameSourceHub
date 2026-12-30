# Types de contenu des consoles

**Français** · [English](ROM_CONTENT_API.en.md) · [Sommaire](README.md) · [API et intégrations](CLIENT_API.md)

Le catalogue console ne contient pas que des jeux : il liste aussi des BIOS, des firmwares, des utilitaires et des démos. Cette page explique comment l’API Discovery des consoles les distingue. Ce contrat date de la 0.1.236 ; il est additif : sans paramètre, les vues ne montrent que les jeux (`content_type=game`), et aucun import du catalogue complet n’est nécessaire.

`GET /api/rom-discovery/games?content_type=bios&limit=24&offset=0`

Le paramètre `content_type` accepte `game`, `bios`, `firmware`, `utility`, `demo`, `all` sur les routes games, facets, détail et releases. Les liens detailPath/releasesPath conservent le filtre ; utiliser ces liens et ajouter les paramètres de pagination avec un parseur d'URL. Les totaux de page concernent le filtre choisi. `gameCount`/`releaseCount` globaux restent les compteurs des jeux ; `quality.contentTypeCounts` compte les variantes par type, pas les familles ni les fichiers. Le tri variants suit le type demandé.

Capacités : `contentClassificationVersion=1`, `defaultContentType=game`, `contentTypes`, `systemAssetsSeparated=true`, `downloadsContentTypes=[game]`. Les fichiers système passent par leur propre parcours, [`/api/rom-discovery/system-assets`](CLIENT_API.md#fichiers-système-pour-romdeck), annoncé par `supportsSystemAssetInstall=true`. `firmwareProvided=false` reste exact : le serveur ne fournit ni n’installe lui-même de firmware.

Les cartes exposent `content_type`, `content_label`, `is_system_asset`, `is_playable_game`, `content_verified=false` et `gameInstallSupported`. `all` regroupe les différents types dans une liste ; chaque carte garde son type réel et sa propre capacité d’installation. Les releases individuelles fournissent le type précis et sa provenance (`source_metadata`, `title_marker`, `default_unverified`), ainsi que `intended_use`. Une classification décrit une indication de source/titre ; elle ne certifie pas le contenu des octets, le support d'un émulateur ni la légitimité d'un fichier système.

Dans ces listes, BIOS, firmwares et utilitaires restent séparés du parcours d'installation de jeu : `downloadsPath=null`, `gameInstallSupported=false`. Leur présence de liens référencés peut être comptée sans les rendre installables. Les démos sont également consultables séparément, sans étendre le contrat de téléchargement actuel. Aucun téléchargement ni réglage d'émulateur n'est lancé. Les endpoints unitaires continuent de refuser le contenu hors jeu.

Les tailles positives déclarées sont projetées depuis catalog_size ou l'artefact unique ; plusieurs artefacts ne sont ni additionnés ni traités comme des miroirs sans preuve. `sizes.downloadBytes` est distinct de `installedBytes=null`, avec `payloadVerified=false`. Inconnue reste null.

Les exports conservent les lignes système avec un type explicite ; l'enrichissement entre familles ne mélange plus les jeux et les contenus système. La reconstruction du snapshot applique la classification au catalogue historique sans scan distant ni changement des manifests sources. La reconstruction n'étend pas la couverture de collecte.
