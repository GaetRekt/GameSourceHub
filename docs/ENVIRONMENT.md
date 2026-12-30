# Variables d’environnement

**Français** · [English](ENVIRONMENT.en.md) · [Sommaire](README.md) · [Installation](INSTALLATION.md)

Toutes les variables que le serveur lit, avec leur valeur par défaut. Avec Docker, elles se placent
dans le fichier `.env` à côté de `docker-compose.yml` ; le Compose fourni transmet les plus courantes
au conteneur, les autres s’ajoutent à sa section `environment`. Un booléen vaut « vrai » pour `1`,
`true`, `yes` ou `on`, et « faux » pour `0`, `false`, `no` ou `off`.

La plupart des instances n’ont besoin que de `GSH_AUTH_TOKEN`, des adresses publiques si des clients
passent par un reverse proxy, et des identifiants IGDB. Les autres variables servent à adapter le
serveur à une petite machine ou à diagnostiquer un problème.

## Accès et sécurité

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_AUTH_TOKEN` | *(vide)* | Protège l’interface et l’API (Bearer ou Basic), sauf `/healthz`. Dans le navigateur : n’importe quel nom d’utilisateur, ce jeton comme mot de passe. **Indispensable** dès que le port est joignable par d’autres machines. |
| `GSH_AUTH_USER` | *(vide)* | Impose un nom d’utilisateur pour l’authentification Basic. Vide : tout nom est accepté. |
| `GSH_CSRF_PROTECTION` | `1` | Refuse les requêtes d’écriture envoyées par un navigateur depuis une autre origine. |
| `GSH_TRUSTED_ORIGINS` | *(vide)* | Origines supplémentaires acceptées (séparées par des virgules), par exemple l’adresse publique derrière un reverse proxy qui réécrit l’en-tête `Host`. |
| `GSH_PUBLIC_DISCOVERY` | `0` | Ouvre sans jeton les lectures de navigation Discovery (PC et consoles). N’ouvre ni les téléchargements, ni les réglages. |
| `GSH_PUBLIC_MEDIA` | `0` | Ouvre sans jeton la lecture des images (`GET` et `HEAD` sur `/api/media/*`). |
| `GSH_PUBLIC_DOWNLOADS` | `0` | Ouvre sans jeton les unités de téléchargement (`/api/store-downloads/`, `/api/rom-store-downloads/`) et les fichiers `/download/exports/…`. |
| `GSH_PUBLIC_RESOLVER` | `0` | Ouvre sans jeton `/api/download-resolver/*`. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Adresses des reverse proxies autorisés à poser `X-Forwarded-For`. Ne jamais mettre `*` si le port est joignable sans passer par le proxy. |

Chaque ouverture publique a sa propre portée : en ouvrir une ne donne accès ni à l’administration, ni
aux autres.

## Adresses annoncées aux clients

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_DISCOVERY_PUBLIC_URL` | *(vide)* | Origine HTTPS de GameSourceHub écrite dans les catalogues, pour que les clients trouvent l’API Discovery. |
| `GSH_RESOLVER_PUBLIC_URL` | *(vide)* | Adresse HTTPS du résolveur de liens annoncée dans les catalogues. Remplace le réglage de la page Publication. |
| `GSH_MEDIA_PUBLIC_URL` | *(vide)* | Adresse de l’API des images annoncée dans les catalogues ; active le service d’images. |

## Extensions de sources

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_SOURCE_INSTALL_TOKEN` | *(vide)* | Jeton demandé pour importer ou retirer une extension depuis la console (en-tête `X-GSH-Install-Token`). Vide : import en ligne de commande seulement, sauf si la console est protégée par `GSH_AUTH_TOKEN`. À écrire dans le `.env` depuis le terminal du serveur. |
| `GSH_CLOUDFLARE_SOLVER_URL` | *(vide)* | Adresse d’un service FlareSolverr ou Byparr pour les pages de scan bloquées par Cloudflare (par exemple `http://byparr:8191`). Vide : réglage de la console, sinon détection de `gsh-byparr`, `byparr` ou `flaresolverr` sur le réseau ; `off` : jamais. |
| `GSH_SOURCES_DIR` | *(vide)* | Dossiers d’extensions chargés en lecture seule, séparés par `:` (développement et tests). Une extension installée dans `data/sources/` l’emporte. |

## Données et conteneur

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_ROOT` | dossier du code | Dossier qui contient `data/` et `exports/`. Utile pour lancer le serveur hors Docker sans toucher aux données d’une autre installation. |
| `GSH_RUN_AS` | `10001:10001` (image) | Utilisateur du serveur dans le conteneur (`uid:gid`). Le conteneur démarre en root, donne `data/` et `exports/` à cet utilisateur, puis quitte root. `0:0` garde root. Sans effet hors Docker tant qu’elle n’est pas définie. |
| `GSH_MEMORY_LIMIT` | `0` | Plafond de mémoire du conteneur dans le Compose fourni (`mem_limit`), par exemple `5g` sur une machine de 6 Gio. `0` : aucun plafond. |
| `GSH_MEMORY_SWAP_LIMIT` | `0` | Mémoire plus fichier d’échange (`memswap_limit`), par exemple `9g` avec `GSH_MEMORY_LIMIT=5g`. Garder plusieurs Gio d’échange : une reconstruction du catalogue atteint le plafond avec son cache de fichiers. `0` : valeur par défaut de Docker. |
| `TZ` | `Europe/Paris` (Compose) | Fuseau horaire du conteneur, utilisé par les planifications et les journaux. |

## Gros travaux et mémoire

Les scans, les reconstructions des catalogues PC et console, l’index des téléchargements et les
publications passent par un contrôle d’admission : un gros travail attend quand un travail
incompatible tourne, ou quand d’autres tournent et que la mémoire disponible ne suffit pas. Ce
contrôle n’interrompt jamais un travail en cours. Son état se lit dans `GET /api/ops/overview`
(`heavyWork`).

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_ADMISSION` | `1` | `0` désactive tout le contrôle d’admission. |
| `GSH_ADMISSION_MEMORY` | `1` | `0` garde les règles d’incompatibilité mais ne regarde plus la mémoire. |
| `GSH_ADMISSION_RESERVE_MB` | `512` | Mémoire (Mio) gardée libre en plus du besoin estimé du travail. |
| `GSH_ADMISSION_<TYPE>_MB` | selon le type | Besoin estimé d’un type de travail (Mio) : `SCAN_INCREMENTAL` 512, `SCAN_FULL` 1536, `PC_BUILD` 2048, `ROM_BUILD` 2560, `ROM_SNAPSHOT` 1024, `DOWNLOAD_INDEX` 512, `PUBLISH` 2048, `BROWSER` 768. |
| `GSH_ADMISSION_MAX_WAIT_MINUTES` | `480` | Au-delà de cette attente, le travail démarre quand même. `0` : attente sans limite. |
| `GSH_ADMISSION_POLL_SECONDS` | `5` | Intervalle entre deux vérifications pendant l’attente. |
| `GSH_UNIFIED_ISOLATED` | `1` | Reconstruit le catalogue PC dans un processus séparé, qui rend toute sa mémoire en se terminant. `0` : dans le processus du serveur. |
| `GSH_ROM_EXPORT_ISOLATED` | `1` | Même chose pour l’export du catalogue console. |
| `GSH_ROM_SNAPSHOT_ISOLATED` | `1` | Même chose pour l’instantané Discovery des consoles. |
| `GSH_UNIFIED_PROVISIONAL_MIN_AVAILABLE_MB` | `4096` | Pendant un scan, la reconstruction provisoire du catalogue PC attend cette mémoire disponible (Mio). |
| `GSH_UNIFIED_BATCH_DELAY` | `2.0` | Secondes d’attente pour regrouper plusieurs scans terminés en une seule reconstruction (0,5 à 15). |
| `GSH_UNIFIED_BATCH_MAX_WAIT_MINUTES` | `5` | Attente maximale de ce regroupement. |
| `GSH_UNIFIED_POST_PROVISIONAL_POLL` | `30` | Intervalle (s) de vérification après une reconstruction provisoire. |
| `GSH_SKIP_UNCHANGED_UNIFIED` | `1` | Ne reconstruit pas le catalogue PC quand aucune source n’a changé. `0` : reconstruit à chaque fois. |
| `GSH_PC_LOAD_WORKERS` | min(4, CPU) | Processus qui chargent en parallèle les sources inchangées pendant la reconstruction du catalogue PC (environ 0,6 Gio chacun). `0` : chargement séquentiel. |
| `GSH_BUILD_GC_FREEZE` | `1` | Gèle le ramasse-miettes de Python pendant la reconstruction PC, une fois les sources chargées. `0` désactive. |
| `GSH_MEMO_MAXSIZE` | `524288` | Taille des caches internes de la reconstruction (entrées par cache). |
| `GSH_LOW_MEMORY_EXPORT_MIN_ITEMS` | `8000` | À partir de ce nombre de versions, les exports sont écrits en flux plutôt que construits entiers en mémoire. |
| `GSH_MEMORY_TRIM` | `1` | Rend au système la mémoire libérée après les gros travaux (Linux). |
| `GSH_MEMORY_IDLE_TRIM_MIB` | `1024` | Au repos, au-dessus de cette mémoire (Mio), le serveur rend la mémoire libérée toutes les 5 minutes, sans vider les caches qui servent les clients. `0` désactive. |
| `GSH_CATALOG_ADMIN_IDLE_MINUTES` | `20` | Minutes sans demande après lesquelles la vue du catalogue de la page Identités est libérée. `0` la garde. |
| `GSH_CATALOG_ADMIN_PREWARM` | `1` | Prépare cette vue après une reconstruction, pour que le clic suivant n’attende pas. |
| `GSH_ROM_SNAPSHOT_MAX_MIB` | `4096` | Taille maximale de l’instantané console (`data/discovery/rom-store.sqlite3`), 256 au minimum. |
| `GSH_STORE_DOWNLOADS_MAX_MB` | automatique | Taille maximale de l’index des téléchargements : 512 Mio, ou la taille du catalogue s’il est plus gros. |
| `GSH_DOWNLOAD_INDEX_MAX_DEFER_MINUTES` | `10` | Durée maximale pendant laquelle la construction de cet index peut être différée. |
| `GSH_STORE_DOWNLOADS_PREWARM` | `1` | Construit l’index des téléchargements au démarrage plutôt qu’à la première demande. |
| `GSH_BROWSE_PREWARM` | `1` | Prépare les premières pages Discovery au démarrage (lecture seule). |
| `GSH_SCHEDULER_STARTUP_DELAY_MAX_SECONDS` | `900` | Délai maximal avant les premiers scans planifiés après un démarrage, pour ne pas les empiler sur la préparation des index. |

## Navigateurs du serveur

Certaines sources et certains liens demandent un navigateur Chromium sans écran. Chaque navigateur
occupe une place pendant toute sa durée de vie.

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_BROWSER_SLOTS` | `3` | Nombre maximal de navigateurs ouverts en même temps. `0` : pas de limite. |
| `GSH_BROWSER_RESERVED_SLOTS` | `1` | Places jamais prises par un scan, gardées pour les résolutions demandées par les clients et les connexions de compte. |
| `GSH_BROWSER_CLIENT_WAIT_SECONDS` | `10` | Attente d’une place pour une demande d’un client ; au-delà, la réponse est `browser_busy` avec un délai de nouvel essai. |
| `GSH_BROWSER_SCAN_WAIT_SECONDS` | `300` | Attente d’une place pour une page lue par un scan. |
| `GSH_BROWSER_JS_HEAP_MB` | `256` | Mémoire JavaScript accordée à chaque navigateur. |

## Résolution et inspection des liens

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_RESOLVER_CONCURRENCY` | `4` | Résolutions de liens traitées en même temps (1 à 16). |
| `GSH_HOSTER_CACHE_TTL` | `120` | Secondes pendant lesquelles une résolution d’hébergeur est réutilisée (0 à 900). |
| `GSH_HOSTER_CIRCUIT_FAILURES` | `5` | Échecs successifs après lesquels un hébergeur est mis en pause. |
| `GSH_HOSTER_CIRCUIT_SECONDS` | `120` | Durée de cette pause. |
| `GSH_FREE_HOSTER_BROWSER_ENABLED` | `1` | Autorise le navigateur du serveur pour les hébergeurs gratuits qui ne demandent qu’un bouton public. |
| `GSH_FREE_HOSTER_BROWSER_CLICKS` | `5` | Nombre maximal de clics sur ces pages (1 à 10). |
| `GSH_FREE_HOSTER_BROWSER_TIMEOUT` | `40` | Délai (s) d’une telle résolution (10 à 120). |
| `GSH_GOFILE_TOKEN` | *(vide)* | Jeton de compte GoFile à utiliser plutôt qu’un compte invité. |
| `GSH_INSPECTION_ROUTE_WAIT_SECONDS` | `8` | Attente d’une inspection d’archive console avant de répondre « en cours » avec un délai de nouvel essai. |
| `GSH_ARIA2_SERVER_PROBE` | `0` | Vérification à blanc côté serveur avec aria2. Laisser à `0` si le résolveur est public. |

## Identités et métadonnées

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_IGDB_CLIENT_ID`, `GSH_IGDB_CLIENT_SECRET` | *(vides)* | Identifiants Twitch/IGDB, sinon saisis dans l’interface. |
| `GSH_STEAM_WEB_API_KEY` | *(vide)* | Clé Steam Web API, sinon saisie dans l’interface. |
| `GSH_IDENTITY_AUTO_SCAN` | `1` | Rapproche automatiquement les jeux de leur fiche IGDB ou Steam. |
| `GSH_IDENTITY_EXTERNAL_EXACT` | `1` | Utilise les correspondances exactes entre identifiants externes. |
| `GSH_STEAM_STORE_EXACT` | `1` | Cherche un titre exact dans la boutique Steam pour les jeux encore sans identité. |
| `GSH_IDENTITY_STARTUP_RECOVERY_MAX_FAILURES` | `2` | Arrête la réindexation automatique au démarrage après ce nombre d’interruptions successives. La réindexation manuelle reste possible. |
| `GSH_IDENTITY_REINDEX_ON_STARTUP` | automatique | `1` force une réindexation à chaque démarrage, `0` l’interdit. Par défaut, seulement si l’export est absent ou périmé. |
| `GSH_SOURCE_YEAR_PAGES` | `800` | Pages de source lues par passe pour connaître l’année de sortie des jeux restés sans identité (chaque page une seule fois). `0` désactive. |
| `GSH_IDENTITY_DIAG_KEEP` | `5` | Nombre de rapports de diagnostic d’identité conservés (2 à 20). |
| `GSH_IGDB_MAX_RPS` | `3.2` | Requêtes IGDB par seconde (0,5 à 3,8). |
| `GSH_IGDB_SHARED_RATE` | `1` | Partage ce rythme entre tous les processus de l’installation, reconstructions séparées comprises. |
| `GSH_IGDB_TITLE_WORKERS` | `8` | Recherches de titres IGDB menées en parallèle. |
| `GSH_IGDB_TITLE_MAX_PER_PASS` | `50000` | Recherches de titres au plus par passe. |
| `GSH_IGDB_HTTP_RETRIES` | `4` | Nouveaux essais d’une requête IGDB en échec (0 à 8). |
| `GSH_IGDB_RETRY_BACKOFF` | `0.8` | Délai de base (s) entre ces essais. |
| `GSH_IGDB_METADATA_BATCH_DELAY` | `0.30` | Pause (s) entre deux lots de métadonnées IGDB. |
| `GSH_STEAM_ARTWORK_CHECKS` | `1` | Vérifie en ligne les images Steam des jeux sans jaquette. `0` : cache seulement. |
| `GSH_ENRICH_IDENTITY_MEDIA` | `1` | Ajoute aux versions les images et métadonnées de leur identité. |
| `GSH_ROM_DESCRIPTION_LANGUAGES` | `fr,de,es,it,pt,en` | Langues des descriptions Wikipédia des jeux console. |
| `GSH_ROM_NAME_LANGUAGES` | `en,fr,de,…` | Langues des noms officiels (Wikidata) utilisés pour le rapprochement des jeux console. |
| `GSH_ROM_DESCRIPTION_PAUSE_SECONDS` | `1.0` | Pause entre deux lectures Wikipédia. |
| `GSH_ROM_DESCRIPTION_SPARQL_PAUSE_SECONDS` | `5.0` | Pause entre deux requêtes Wikidata. |
| `GSH_ARCADE_DIRECTORIES` | `1` | Passe quotidienne qui lit le répertoire des archives arcade pour vérifier leurs jeux de ROMs. |
| `GSH_SYSTEM_METADATA_BACKGROUND` | `1` | Actualise en arrière-plan les métadonnées BIOS et firmwares (toutes les 6 h). |
| `GSH_DISCOVERY_RANKINGS_BACKGROUND` | `1` | Actualise en arrière-plan les classements IGDB de Discovery. |

## Scans

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_SCRAPER_WORKERS` | `4` | Scans menés en même temps (1 à 8). |
| `GSH_SCRAPER_MEMORY_CAP` | `1` | Sur une petite machine, réduit ce nombre selon la mémoire : 1 sous 5 Gio, 2 sous 10 Gio. `0` désactive. |

## Images

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_MEDIA_CACHE_MAX_GIB` | 20 (8 sur ARM) | Quota du cache d’images. |
| `GSH_MEDIA_PREFETCH_WORKERS` | 4 (2 sur ARM) | Téléchargements d’images en parallèle pendant le préchargement (1 à 12). |
| `GSH_MEDIA_INTERACTIVE_FETCH_SECONDS` | `8` | Temps accordé à une image demandée par un client, repli compris. |
| `GSH_MEDIA_OPTIMIZE` | réglage de l’interface | Conversion en WebP et réduction des images trop grandes (activées par défaut). |
| `GSH_MEDIA_WEBP_QUALITY` | réglage de l’interface | Qualité WebP (82 par défaut). |
| `GSH_MEDIA_TRACE_TIMING` | `0` | Journalise le détail des temps de toutes les demandes d’images, pas seulement de celles qui dépassent 200 ms. |
| `GSH_INFER_MEDIA_CLIENT_IP` | `0` | Ancien comportement : attribue une demande d’image au client qui a appelé l’API depuis la même adresse IP. Peut se tromper derrière un proxy. |

Les en-têtes `X-GSH-Client` et `X-GSH-Client-Version` envoyés par les clients servent au suivi dans
l’interface ; ce ne sont pas des moyens d’authentification.

## Publication

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_PUBLISH_GIT_USERNAME` | *(vide)* | Nom d’utilisateur Git pour publier dans un dépôt d’organisation. |
| `GSH_PUBLISH_GIT_THRESHOLD_MIB` | `64` | Au-delà de cette taille, la publication passe par Git plutôt que par l’API de la forge (8 à 512). |
| `GSH_PUBLISH_HTTP_RETRIES` | `2` | Nouveaux essais d’un envoi en échec (0 à 5). |
| `GSH_PUBLISH_READ_TIMEOUT_SECONDS` | automatique | Délai minimal de réponse de la forge ; par défaut calculé selon la taille envoyée. |
| `GSH_PUBLISH_WRITE_TIMEOUT_SECONDS` | automatique | Délai minimal d’envoi ; par défaut calculé selon la taille. |

## Maintenance

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_SELF_UPDATE_ENABLED` | `0` | Autorise la mise à jour du code depuis l’interface. |
| `GSH_STATE_BACKUP_MAX_ARCHIVE_MIB` | `8192` | Taille maximale d’une archive de sauvegarde importée. |
| `GSH_STATE_BACKUP_MAX_UNCOMPRESSED_MIB` | `32768` | Taille maximale une fois décompressée. |
| `GSH_STATE_BACKUP_MAX_MEMBERS` | `250000` | Nombre maximal de fichiers dans l’archive. |
| `GSH_STATE_BACKUP_MAX_RATIO` | `1000` | Taux de compression maximal accepté. |
| `GSH_STATE_BACKUP_MIN_FREE_MIB` | `1024` | Espace libre à garder pendant l’import. |

## Développement

| Variable | Défaut | Rôle |
|---|---|---|
| `GSH_SYNC_CATALOG_HEADERS` | `0` | Met à jour l’en-tête des catalogues pendant le démarrage plutôt qu’en arrière-plan. |
| `GSH_SYNC_ROM_REBUILD` | `0` | Reconstruit le catalogue console pendant le démarrage plutôt qu’en arrière-plan. |

`GSH_BOOTSTRAP_MANAGED` et `GSH_BOOTSTRAP_PATH` sont posées par `bootstrap.py` pour la mise à jour
depuis l’interface : ne pas les définir à la main.
