# Discovery PC : la boutique sans catalogue complet

**Français** · [English](DISCOVERY_STORE_API.en.md) · [Sommaire](README.md) · [API et intégrations](CLIENT_API.md)

L’API Discovery permet à un client de parcourir les jeux PC, d’afficher une fiche et de récupérer une seule version, sans télécharger le catalogue entier. Ce contrat complète `gamesourcehub-storefront-v1` sans changer ses routes ; `storeContractVersion: 1` annonce les fonctions de boutique. Un client doit l’implémenter pour s’en servir : GameSourceHub ne modifie pas le code des clients.

## Connexion et parcours sans catalogue complet

Configurer l’origine HTTPS de GameSourceHub ou son URL `/api/discovery/bootstrap`. Les chemins JSON commençant par `/` sont relatifs à cette origine. Le client ne doit importer ni `catalog.json` ni `catalog.index.json` pour naviguer, afficher une fiche ou récupérer une seule version.

1. `GET /api/discovery/bootstrap` : fonctionnalités, chemins, droits séparés, limites et état des classements.
2. `GET /api/discovery/home?section_limit=12` : sections de cartes, Top 50 local, sélections IGDB disponibles, catégories et vedette éventuelle.
3. `GET /api/discovery/collections` : descripteurs des collections, disponibilité, provenance et fraîcheur.
4. `GET /api/discovery/collections/top_50?limit=24&offset=0` : page d’une collection.
5. `GET /api/discovery/games?q=hades&genre=Action&limit=24` : recherche locale filtrée. Les paramètres existants restent supportés : source, plateforme, thème, mode, coopération, multijoueur, écran partagé, tri, offset, extras, similar_to, seed aléatoire, et `files_platform` (`linux`, `macos`, `windows`) pour ne garder que les jeux dont une version a des fichiers pour ce système.
6. `GET /api/discovery/games/pc%3Asteam%3A1145360` : carte, description et métadonnées d’un jeu.
7. `GET /api/discovery/games/pc%3Asteam%3A1145360/releases?limit=24` : versions du seul jeu choisi. Suivre `nextOffset` jusqu’à `null`.
8. Après sélection explicite d’une version, `GET /api/store-downloads/releases/RELEASE_ID` : URI, identifiants d’URI, options/groupes/multipart et exigences nécessaires au client pour cette version.
9. Si une URI exige une résolution, utiliser le contrat existant `/api/download-resolver/resolve`. GameDeck reste responsable de la sélection, de la résolution autorisée, du téléchargement, de la vérification, de l’extraction et de l’installation.

Les réponses ne déclenchent aucun téléchargement de jeu. Le serveur ne transmet pas toute la bibliothèque et n’exige pas de connexion Steam de l’utilisateur.

## Collections et signification

| ID | Signification |
| --- | --- |
| `recommended` | Qualité des métadonnées du catalogue local ; heuristique |
| `top_50` | Jusqu’à 50 jeux locaux avec note pondérée par son nombre de votes ; heuristique |
| `recently_added` | Derniers ajouts au catalogue GameSourceHub |
| `new_releases` | Dates de sortie des jeux déjà publiés, par ordre décroissant |
| `coop` | Jeux marqués coopération dans l’index |
| `split_screen` | Jeux dont les métadonnées indiquent un écran partagé |
| `igdb_trending` | Visites de pages IGDB, proxy de tendance ; aucune prétention de popularité universelle |
| `igdb_most_wanted` | Ajouts aux listes « Want to Play » IGDB |
| `igdb_playing` | Listes « Playing » IGDB ; ce ne sont pas des joueurs simultanés |
| `igdb_steam_most_played` | Pic de joueurs Steam sur 24 h fourni par IGDB |
| `igdb_steam_top_sellers` | Indicateur de meilleures ventes Steam fourni par IGDB |
| `igdb_wishlisted_upcoming` | Jeux à venir les plus souhaités, indicateur Steam via IGDB |
| `igdb_twitch_watched` | Heures regardées sur Twitch sur 24 h via IGDB |
| `igdb_top_rated` | Requête IGDB : jeux PC déjà sortis, note globale, au moins 50 votes |
| `igdb_recent_hits` | Requête IGDB : sorties PC des 90 derniers jours, au moins 10 votes, triées par note |
| `igdb_upcoming` | Requête IGDB : dates de sortie PC dans les 365 prochains jours |

Les listes externes sont filtrées sur PC et sur les jeux principaux/remakes/remasters/extensions autonomes lorsque le type est fourni. Elles renvoient jusqu’à 50 jeux : aucun remplissage artificiel si l’échantillon ne contient pas 50 jeux admissibles. Les primitives examinent les 100 premières lignes du fournisseur ; les requêtes par note/date jusqu’à 200. Les positions des primitives sont conservées, y compris les trous dus aux filtres PC/disponibilité. Les listes ne prétendent pas explorer la totalité d’IGDB.

Le Top 50 local utilise `(note × votes + 70 × 20) / (votes + 20)`. Un nombre de votes inconnu vaut zéro ; le résultat est un classement de confiance choisi par GameSourceHub, pas une mesure de popularité. Les réponses indiquent `provider`, `metric`/`strategy` et `heuristic`.

`available_only=true` est la valeur par défaut des collections IGDB : elle conserve les jeux résolus dans l’index local. Cette présence ne garantit pas qu’un lien distant fonctionne. `available_only=false` ajoute les jeux informatifs IGDB présents dans le cache, même sans version GameSourceHub. Ceux-ci portent `availability.state: metadata_only`, zéro version et aucun `releasesPath`. GameDeck doit afficher « aucune version disponible » et ne pas proposer d’installation automatique.

`availability.hasReleaseCandidates` indique la présence de candidats déclarés ; `downloadReadinessChecked: false` rappelle qu’aucune vérification réseau de ces liens n’a eu lieu pendant la navigation. Une version peut aussi nécessiter le jeu de base, une résolution interactive ou des prérequis d’exécution.

## Recommandations et métadonnées

`GET /api/discovery/recommendations?seed_ids=pc:igdb:123,pc:steam:456&exclude_ids=pc:steam:789&limit=24` accepte jusqu’à huit graines et cent exclusions, dans les limites de longueur des paramètres HTTP. Les identifiants alternatifs résolvent vers une identité canonique unique ; les correspondances ambiguës sont refusées. L’API exclut les graines et les exclusions connues, utilise les genres/thèmes/modes communs et fournit `recommendationReason`.

Sans graine exploitable ou sans résultat similaire, elle propose un repli de qualité locale en respectant les exclusions, avec `fallbackUsed`, `coldStart` et la stratégie explicite. `personalized` reste faux : le serveur ne connaît pas l’historique privé du joueur. Les réponses de recommandations sont `private, no-store`.

Les lots `/api/discovery/cards?ids=...` et `/api/discovery/metadata?ids=...` prennent jusqu’à 100 identifiants, gardent l’ordre et renvoient les absents dans `missing`. Ils couvrent aussi les fiches IGDB informatives en cache. Les champs historiques `title`, `display_title`, `requested_id` et `requested_game_id` restent présents selon le contrat existant.

Les nouvelles publications canoniques conservent des captures, vidéos et langues en quantités bornées, uniquement sur `games[]`, pas sur chaque ligne de version. Les fiches existantes reçoivent ces compléments lors d’une future publication ; aucun scan/rebuild du catalogue réel n’est automatiquement lancé par cette évolution. Les sélections IGDB ont leurs propres fiches enrichies en cache. Les cartes locales utilisent les chemins média existants ; les fiches externes peuvent fournir une URL d’image IGDB directe, sans jeton client.

## Fraîcheur, cache et limites

Les appels publics Discover ne déclenchent aucun appel à l’API IGDB. Un rafraîchissement serveur indépendant utilise les identifiants IGDB existants, avec le limiteur de débit partagé. Il est activé par défaut lorsqu’IGDB est configuré et vérifie son cache toutes les cinq minutes après un délai initial de 45 secondes. La période de récupération vaut 24 h par défaut, réglable de 6 à 168 h.

- `GET /api/discovery-admin/settings` : état et réglages, réservé à l’administration.
- `POST /api/discovery-admin/settings` : `{ "enabled": true, "refreshHours": 24 }`.
- `POST /api/discovery-admin/rankings/refresh` : réponse 202, lancement en arrière-plan ; consulter ensuite l’état.
- `GSH_DISCOVERY_RANKINGS_BACKGROUND=0` permet de désactiver uniquement le rafraîchissement automatique.

Les réponses portent leurs dates et `stale`. Une erreur fournisseur conserve un ancien classement pendant au plus sept jours, avec son âge original. Un classement indisponible reste explicitement vide ; il n’est jamais remplacé silencieusement par un faux classement local. Le cache est écrit atomiquement et borné à 12 Mio ; les réponses fournisseur sont bornées à 6 Mio et les requêtes ont un délai réseau limité. Un seul rafraîchissement fonctionne à la fois.

`GET /api/discovery/revision` conserve `catalogRevision` et ajoute `storeRevision` et `rankingsUpdatedAt` pour détecter une nouvelle sélection sans recharger un catalogue complet. Les lectures utilisent les ETag et les réponses conditionnelles existantes.

La base dérivée des versions de téléchargement est construite en flux à partir du manifeste serveur, sans le charger intégralement en RAM, puis interrogée par `release_id`. Elle est privée, limitée à 512 Mio ou à la taille du catalogue s’il est plus gros (voir `GSH_STORE_DOWNLOADS_MAX_MB`), liée à l’empreinte du manifeste et invalidée à sa modification. Au plus deux requêtes de cette famille occupent des lecteurs simultanément. Une version ambiguë, partielle au-delà des limites ou contenant une adresse non prise en charge est refusée.

## Permissions et compatibilité

`GSH_PUBLIC_DISCOVERY` ouvre uniquement les lectures de navigation. **Il n’ouvre pas les téléchargements ni les réglages.** Le client s’authentifie comme pour l’instance ou le propriétaire active séparément `GSH_PUBLIC_DOWNLOADS` pour `/api/store-downloads/`. Le resolver conserve sa propre règle `GSH_PUBLIC_RESOLVER`. Les réponses de versions téléchargeables sont `private, no-store` ; les éventuels mots de passe d’archives déjà publiés ne figurent que dans cette réponse autorisée, jamais dans les collections publiques. Aucun jeton IGDB, cookie serveur, en-tête arbitraire ou configuration fournisseur n’est exposé.

Le proxy doit laisser passer les nouvelles routes de navigation et celles de téléchargement/résolution réellement autorisées. L’alias historique `/api/media/discovery/` respecte les droits Discover ; les chemins de téléchargement restent à la racine de l’origine.

Les instantanés Discovery et l’index des téléchargements sont des données dérivées : ils se reconstruisent depuis les catalogues quand leur format change, sans toucher aux données des sources.

Référence fournisseur : [IGDB API — PopScore, popularités et limites](https://api-docs.igdb.com/#popscore). L’API fournit les données ; les méthodes de sélection et les contrats décrits ici sont ceux de GameSourceHub.
