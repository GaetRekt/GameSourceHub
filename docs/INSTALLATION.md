# Installer et configurer GameSourceHub

**Français** · [English](INSTALLATION.en.md) · [Sommaire](README.md) · [Projet](../README.md)

## Prérequis et installation

Docker et son plugin Compose, un dossier persistant pour le projet, de l’espace pour données/médias/exports et un accès réseau aux sources utilisées. Le Dockerfile fournit Python3.12, Chromium/driver, aria2 et Git. La taille du catalogue, les médias et les tâches actives influencent les besoins réels ; mesurer l’instance plutôt que reprendre un chiffre universel.

1. Télécharger le ZIP source d’une release publiée et son fichier SHA256, depuis le même tag.
2. Vérifier l’archive avec `sha256sum -c NOM_SOURCE.zip.sha256`, puis extraire dans un dossier dédié.
3. Créer un `.env` privé avec les options souhaitées, notamment `GSH_AUTH_TOKEN`. Ne pas le committer ou le joindre aux diagnostics publics.
4. Exécuter `docker compose build`, puis `docker compose up -d` et `docker compose ps` dans ce dossier.
5. Ouvrir http://localhost:8787 et vérifier `/healthz`. Les commandes supposent une nouvelle installation ; conserver les paramètres existants lors d’une mise à jour.

Le Compose fourni publie `8787:8787` : l’authentification est importante si le réseau peut atteindre ce port. Pour une installation uniquement locale, adapter ce mapping à `127.0.0.1:8787:8787` dans votre configuration avant de démarrer. Ne pas appliquer ce changement implicitement à une instance existante.

## Paramètres utiles

| Variable | Usage |
| --- | --- |
| GSH_AUTH_TOKEN | Mot de passe de l’interface / jeton API ; navigateur avec nom d’utilisateur libre |
| GSH_TRUSTED_ORIGINS | Origines autorisées derrière un reverse proxy |
| GSH_DISCOVERY_PUBLIC_URL | Origine HTTPS annoncée aux clients pour Discovery |
| GSH_PUBLIC_DISCOVERY | Lecture anonyme des routes Discovery prévues à cet effet |
| GSH_PUBLIC_MEDIA | Lecture anonyme des médias ; indépendante de Discovery |
| GSH_PUBLIC_DOWNLOADS | Accès public aux téléchargements prévus par l’API |
| GSH_PUBLIC_RESOLVER | Accès public aux fonctions de résolution prévues par l’API |
| GSH_RESOLVER_PUBLIC_URL | Origine HTTPS annoncée pour le resolver distant |
| GSH_MEDIA_PUBLIC_URL | Origine annoncée pour les médias |
| GSH_MEDIA_CACHE_MAX_GIB | Quota du cache d’images |
| GSH_SELF_UPDATE_ENABLED | Activation explicite des mises à jour depuis l’interface |
| GSH_ROOT | Dossier d’état pour une exécution Python isolée |

Les ouvertures publiques sont désactivées par défaut et n’ouvrent jamais l’administration. Toutes les variables, y compris celles qui adaptent le serveur à une petite machine, sont décrites dans [Environnement](ENVIRONMENT.md). Lire aussi les commentaires du [Compose](../docker-compose.yml). Les réglages de sessions des sources s’enregistrent dans l’interface privée, jamais dans ce dépôt.

## Reverse proxy et clients

Transmettre les routes nécessaires `/api/discovery/`, `/api/rom-discovery/`, `/api/store-downloads/`, `/api/rom-store-downloads/`, `/api/media/` et les routes de resolver utilisées, selon les capacités annoncées. Préserver l’authentification et les en-têtes de cache. Contrôler depuis le client les URLs effectivement annoncées ; un HTTP200 HTML d’un portail de connexion n’est pas une réponse JSON Discovery.

## Données et mise à jour

`data/` contient SQLite, index dérivés, manifests, métadonnées et caches ; `exports/` contient les sorties publiables. Ne pas les remplacer avec une archive source. Préserver `.env`, Compose, sessions, données et montages. La construction de l’image ne remplace pas la validation des migrations et de la compatibilité avec l’ancien code.

Pour une instance existante : relever version/état, vérifier la nouvelle archive, lire le changelog et les migrations, attendre la fin des jobs et préparer le retour au code/image précédent. Une simple modification de code compatible peut suivre une procédure sans copie intégrale des données ; une migration risquée exige une protection adaptée. Ne pas exécuter `docker compose down -v` pour mettre à jour.

### Utilisateur du conteneur

Le serveur tourne sous l’utilisateur `gsh` (10001:10001), plus en root. Le conteneur démarre en root le temps de donner `data/` et `exports/` à cet utilisateur, puis quitte root : une installation existante est reprise au premier démarrage, sans manipulation. Sur l’hôte, ces fichiers appartiennent ensuite à l’identifiant 10001.

- Autre utilisateur : `GSH_RUN_AS=1000:1000` dans `.env` (par exemple celui qui possède le dossier sur l’hôte). Rester en root : `GSH_RUN_AS=0:0`.
- Écrire dans `data/` depuis l’hôte ou par `docker exec` : le faire sous le même utilisateur (`docker exec -u 10001:10001 …`). Un fichier créé en root est repris au démarrage suivant.
- Si le changement de propriétaire est refusé (volume en lecture seule, partage réseau), le serveur reste en root et l’écrit dans son journal.
- Revenir à une image antérieure reste possible : root lit et écrit ces fichiers.

Le Compose fourni limite aussi le journal du conteneur à 3 fichiers de 20 Mo, et accepte un plafond de mémoire (`GSH_MEMORY_LIMIT`, `GSH_MEMORY_SWAP_LIMIT`). Une installation qui garde son propre fichier Compose doit recopier ces lignes pour en bénéficier.

Les procédures d’exploitation d’une installation personnelle sont distinctes du dépôt applicatif. [Exploitation et dépannage](EXPLOITATION.md).

## Autres modes de lancement

Le [guide des exemples de déploiement](../deployment/README.md) regroupe le profil Compose ARM64, le lanceur Python et l’exemple systemd.
