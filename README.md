<p align="center">
  <img src="app/static/brand/logo.svg" width="880" alt="GameSourceHub — le catalogue commun de GameDeck et ROMDeck">
</p>

<p align="center">
  <a href="https://github.com/GaetRekt/GameSourceHub/releases"><img alt="Version" src="https://img.shields.io/badge/version-0.1.460-4aa8ff?style=flat-square"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-5ef2c4?style=flat-square&logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-SQLite-8b7cff?style=flat-square&logo=fastapi&logoColor=white">
  <img alt="Docker" src="https://img.shields.io/badge/docker-amd64%20%7C%20arm64-4aa8ff?style=flat-square&logo=docker&logoColor=white">
  <img alt="Console FR / EN" src="https://img.shields.io/badge/console-FR%20%7C%20EN-5ef2c4?style=flat-square">
</p>

<p align="center">
  <a href="#installation">Installation</a> ·
  <a href="docs/README.md">Documentation</a> ·
  <a href="docs/SOURCES.md">Écrire une source</a> ·
  <a href="docs/CLIENT_API.md">API</a> ·
  <a href="CHANGELOG.md">Changelog</a> ·
  <a href="README.en.md">English</a>
</p>

---

<!-- ai-notice -->
> [!IMPORTANT]
> **Projet réalisé avec l'IA, à l'état d'ébauche.** Le code et la documentation de ce dépôt ont été écrits avec l'aide de l'intelligence artificielle. Ce n'est pas un produit fini : il sert à proposer des idées et à montrer ce qu'il est possible de faire. Libre à vous de l'essayer et de le reprendre ; il est fourni sans garantie ni suivi promis.

**GameSourceHub** rassemble des sources de jeux PC et consoles dans un seul catalogue, propre et consultable par API. Il relie chaque fiche au bon jeu, l’enrichit (jaquettes, dates, genres), suit l’état de chaque lien et prépare tout ce dont un client a besoin pour installer : méthodes de téléchargement, BIOS, firmwares et composants d’émulation.

Il sert de fournisseur à deux clients : **GameDeck** pour les jeux PC et **ROMDeck** pour les consoles. Une console web, en français ou en anglais, permet de tout piloter.

**Livré sans aucune source.** Chaque source est une extension que l’on installe soi-même : un petit dossier de code qui lit un site, un flux ou une API. Les extensions s’exportent et s’importent d’une installation à l’autre, une par une ou toutes ensemble.

La documentation détaillée (`docs/`) existe en français et en anglais ; cette page la résume.

## Sommaire

- [En bref](#en-bref)
- [Captures](#captures)
- [Ce que fait GameSourceHub](#ce-que-fait-gamesourcehub)
- [Ce qu’il ne fait pas](#ce-qu-il-ne-fait-pas)
- [Hébergeurs de liens : gérés ou non](#hébergeurs-de-liens-gérés-ou-non)
- [Les extensions de sources](#les-extensions-de-sources)
- [La console : rubriques et langues](#la-console-rubriques-et-langues)
- [Installation](#installation)
- [Configuration et sécurité](#configuration-et-sécurité)
- [L’API en 30 secondes](#l-api-en-30-secondes)
- [Ce que GameSourceHub vérifie, et ce qu’il ne vérifie pas](#ce-que-gamesourcehub-vérifie-et-ce-qu-il-ne-vérifie-pas)
- [Comment ça s’articule](#comment-ça-s-articule)
- [Le dépôt](#le-dépôt)
- [Contribuer](#contribuer)
- [Licence et provenance](#licence-et-provenance)

## En bref

- **Des sources en extensions.** Le serveur charge les extensions installées dans `data/sources`. La console les exporte (`.gshsource`, sans réglage secret), les importe, les renomme et les retire. Le dépôt n’en contient aucune, seulement un [exemple documenté](docs/examples/example-json-feed).
- **Un catalogue, plusieurs sources.** Les fiches de chaque source sont regroupées par jeu. Les régions, langues, versions et formats sont conservés, ainsi que la provenance de chaque lien.
- **Des fiches complètes.** Les identités sont rapprochées d’IGDB et de Steam avec des règles strictes. Les jaquettes viennent d’IGDB, de Steam ou de libretro-thumbnails, et chaque image indique sa provenance.
- **Des liens honnêtes.** Chaque méthode dit d’avance si elle est directe, résolue par le serveur, résolue par le client ou si elle demande une personne. Les liens morts sont signalés et passent en dernier.
- **Jeu, mises à jour et DLC séparés.** Pour les consoles comme la Switch, chaque mise à jour ou DLC est décrit à part, avec sa version et son Title ID quand la source les donne.
- **L’émulation prête à l’emploi.** BIOS, firmwares et clés sont décrits par émulateur, avec versions, empreintes et candidats de téléchargement ; s’y ajoutent les sets MAME vérifiés, les cores libretro et les émulateurs autonomes figés.
- **Une API pensée pour les clients.** Recherche, filtres, pagination et révisions évitent de télécharger tout le catalogue. Chaque réponse non prête donne sa raison.
- **Une console bilingue.** Français ou anglais, choisi d’après la langue du système et modifiable d’un clic.

## Captures

Captures d’une instance de démonstration isolée : deux petites extensions de démonstration (six jeux PC libres, cinq homebrews consoles), l’extension d’exemple du dépôt et aucune donnée privée. Chaque page existe aussi en anglais (boutons FR / EN).

<p align="center"><img src="docs/images/overview.png" width="900" alt="Vue d’ensemble : ce qui tourne en ce moment, santé de l’API, requêtes, cache d’images, mémoire, stockage et alertes."></p>
<p align="center"><sub><b>Vue d’ensemble</b> — ce qui tourne, santé du serveur, activité des clients.</sub></p>

| | |
|:---:|:---:|
| <img src="docs/images/discovery.png" alt="Catalogue : les fiches telles que les clients les reçoivent, avec jaquettes, genres, versions et filtres."> | <img src="docs/images/game-detail.png" alt="Fiche d’un jeu : jaquette, développeur, genres, sources et versions référencées."> |
| **Catalogue** — les fiches telles que GameDeck et ROMDeck les reçoivent | **Fiche d’un jeu** — identité, sources et versions |
| <img src="docs/images/sources.png" alt="Extensions de sources : export de tout ou d’une sélection, import d’un fichier .gshsource ou .zip, liste des extensions installées."> | <img src="docs/images/source-settings.png" alt="Réglages d’une source : nom affiché modifiable, export de l’extension, scans incrémental et complet, planification."> |
| **Extensions** — exporter, importer, recharger | **Réglages d’une source** — la renommer, l’exporter, la scanner |
| <img src="docs/images/identities.png" alt="Identités : correspondances IGDB et Steam, jeux à vérifier ou sans correspondance, bibliothèque des jeux."> | <img src="docs/images/jobs.png" alt="Jobs et journaux : liste des scans filtrable et journal détaillé du job choisi."> |
| **Identités** — revoir et corriger les correspondances | **Tâches & journaux** — suivre un scan, comprendre un échec |
| <img src="docs/images/system-assets.png" alt="BIOS et firmwares : filtres par console, source, émulateur et type, avec versions, dates et tailles déclarées."> | <img src="docs/images/health.png" alt="Santé et maintenance : état de chaque source, durée, échecs et qualité des métadonnées."> |
| **BIOS & firmwares** — besoins par émulateur, versions et sources | **Santé des sources** — chaque source et la qualité de ses données |
| <img src="docs/images/clients.png" alt="Clients et API : santé de l’API, clients GameDeck, erreurs à examiner, cache média et recherche d’un appel par sa trace."> | <img src="docs/images/discovery-en.png" alt="Le catalogue, avec la console en anglais."> |
| **Clients & API** — connexions, médias, journal des requêtes | **En anglais** — toute la console, d’un clic |

## Ce que fait GameSourceHub

### Collecter

- Lance les **scans** des sources installées : incrémental (les nouveautés) ou complet (tout le site), à la main ou planifiés (intervalle, jour, semaine, mois, avec un décalage stable).
- **Reprend** un scan interrompu là où il s’était arrêté quand la source le permet ; un job s’annule proprement au prochain point sûr.
- Respecte le **rythme** de chaque site : intervalle commun entre requêtes, ralentissement automatique sur les réponses 429, nouvelles tentatives bornées sur les erreurs réseau.
- Protège le catalogue publié : un scan complet vide ou anormalement court **ne remplace pas** le précédent ; le dernier état valide est conservé.
- Garde un **journal** par job (étapes, avertissements, erreurs) et des diagnostics exportables en ZIP.

### Construire le catalogue

- **Regroupe** les fiches de toutes les sources par jeu, sans fusionner ce qui doit rester séparé (éditions, démos, hacks, traductions, mises à jour, DLC).
- **Rapproche** chaque jeu d’IGDB et de Steam : titre, année, plateforme et identifiants doivent concorder ; une correspondance douteuse reste « à vérifier » plutôt que d’être forcée.
- Laisse **corriger** à la main (Catalogue → Identités) : lier, délier, changer une jaquette ou une capture. Les corrections sont réappliquées à chaque reconstruction.
- **Enrichit** les fiches : jaquettes, bannières, captures, logos des jeux console, dates, genres ramenés aux noms IGDB, modes de jeu, descriptions par langue.
- **Sert les images** depuis un cache local avec quota, revalidation et conversion facultative en WebP.
- **Publie** des catalogues prêts à l’emploi (format unifié, index compact pour GameDeck, catalogue ROM pour ROMDeck) sur le disque, et en option vers un dépôt Gitea ou GitHub.

### Suivre les liens

- Classe chaque lien selon son **hébergeur** : résolu par le serveur, par le client, demandant une personne, ou non géré (voir [plus bas](#hébergeurs-de-liens-gérés-ou-non)).
- **Résout à la demande** les liens qu’il sait suivre (API publiques, redirections, raccourcisseurs), au moment du clic du client, jamais à l’avance pour tout le catalogue.
- Vérifie l’**état des liens** en tâche de fond, par petites quantités : un lien reconnu inutilisable est retiré des catalogues publiés ; un lien dont l’état est inconnu reste proposé.
- Accepte les **signalements** des clients (lien mort, lien remplacé sur la source) et les revérifie avant d’écarter le lien, pour 30 jours.
- Décrit les **téléchargements en plusieurs parties** et leurs miroirs, partie par partie.

### Préparer l’émulation

- Tient un **catalogue consoles** par familles et éditions : région, langue, format, révision, taille déclarée, empreintes quand la source les donne.
- Décrit les **BIOS, firmwares et clés** par émulateur et par profil, avec versions, dates sourcées, empreintes et candidats de téléchargement épinglés.
- Fournit des **cores libretro** vérifiés (empreinte, architecture), les **sets MAME** contrôlés contre les pilotes et des **émulateurs autonomes** figés à une version.
- Sépare **jeu, mises à jour et DLC**, avec la version et le Title ID quand ils sont connus.
- Répond à des **préflights** : « que faut-il pour lancer ce jeu avec cet émulateur ? », avec la raison précise quand quelque chose manque.

### Servir les clients

- Expose l’**API Discovery** pour les jeux PC et ROM : bootstrap, recherche, filtres, facettes, pagination, révisions de catalogue.
- Annonce ses **capacités** et ses contrats, versionnés, pour que GameDeck et ROMDeck s’adaptent sans deviner.
- Attribue une **trace** à chaque erreur pour la retrouver dans le journal.
- Propose des **catalogues fédérés** : d’autres catalogues publics que GameDeck peut ajouter, sur confirmation du joueur.

### Administrer

- **Console web** en français ou en anglais, utilisable au clavier (`Ctrl K` pour aller à une page).
- **Santé et maintenance** : état de chaque source, qualité des métadonnées, purge des anciens jobs et diagnostics.
- **Sauvegarde et restauration** des résultats (ZIP), avec contrôles de taille et sauvegarde de sécurité automatique.
- **Mises à jour** de GameSourceHub depuis les releases publiées, avec retour possible à la version précédente.

### Ménager la machine

Un catalogue de plusieurs dizaines de milliers de jeux se reconstruit en plusieurs minutes et demande de la mémoire. GameSourceHub organise ce travail pour qu’il ne bloque pas le service :

- **Pas de gros travaux empilés.** Scans, reconstructions des catalogues PC et console, index des téléchargements et publication passent par un contrôle d’admission. Un scan qui arrive pendant une reconstruction attend sa fin ; l’attente est visible dans « Tâches & journaux ». La mémoire disponible est mesurée dans le conteneur, sans compter le cache disque.
- **Reconstructions dans un processus à part.** Le serveur ne garde pas la mémoire d’une reconstruction ; si elle manque, seule la reconstruction s’arrête et le catalogue publié reste servi.
- **Un lien qui change ne reconstruit pas tout.** Quand un lien est déclaré mort ou redevient valide, les catalogues publiés sont refiltrés à partir de leurs copies non filtrées, sans repasser par les identités ni les images.
- **Navigateurs limités.** Les sources qui ont besoin d’un navigateur Chromium se partagent un nombre fixe de places (`GSH_BROWSER_SLOTS`, trois par défaut), dont une toujours gardée pour les connexions de compte et les clics des clients.
- **Peu de travail au repos.** Les vérifications de liens se font par petites quantités et peuvent être mises en pause ; la console interroge moins le serveur quand rien ne tourne ou quand son onglet est caché.

## Ce qu’il ne fait pas

| GameSourceHub… | Pourquoi |
| --- | --- |
| **ne télécharge pas les jeux** | Le téléchargement, l’installation et le lancement sont faits par le client, sur la machine du joueur. |
| **ne fournit aucune source** | Le dépôt est livré vide ; chacun installe les extensions qu’il choisit, sous sa responsabilité. |
| **ne contourne rien** | Aucun CAPTCHA, attente imposée, vérification anti-robot ou contrôle d’accès n’est contourné. Ces liens sont annoncés comme demandant une personne. |
| **n’utilise pas de débrideur** | Aucun service de débridage ni compte premium d’hébergeur n’est intégré. |
| **ne crée pas de compte** | Pour un site à compte, on se connecte une fois avec son propre compte ; rien n’est publié ni écrit sur le site. |
| **n’héberge pas de jeux ni de BIOS** | Ni jeu, ni BIOS, ni firmware, ni clé : il sert des métadonnées et des liens vers les sources. Seuls les cores libretro vérifiés sont servis par le serveur. |
| **n’invente aucune valeur** | Une taille, une version, une empreinte ou une compatibilité inconnue reste inconnue. |
| **ne certifie pas la compatibilité** | Elle dépend de l’émulateur, de sa version, de la région et du jeu ; le client la confirme en lançant. |
| **ne traduit pas les données** | La console est bilingue, mais les titres, descriptions de jeux et journaux restent tels que les sources et le serveur les écrivent. |

## Hébergeurs de liens : gérés ou non

Chaque domaine de lien connu a un statut, que GameDeck et ROMDeck lisent aussi dans les capacités du serveur. La liste complète, domaine par domaine, est dans **docs/HEBERGEURS.md**, générée depuis le registre du code.

| Statut | Ce qui se passe | Domaines |
| --- | --- | :---: |
| **Résolu par GameSourceHub** | Le serveur suit le parcours public (API, redirections, bouton, liste de miroirs) et rend un lien direct. | 12 |
| **Résolu par le client** | Parcours public sans CAPTCHA, mais lié au client (attente, bouton, visite depuis la page de la source) : GameDeck ou ROMDeck le fait. | 5 |
| **Étape humaine** | Une personne doit agir dans un navigateur (CAPTCHA, case à cocher, vérification du site). GameSourceHub ne la contourne pas. | 13 |
| **Non géré** | Pas de parcours gratuit automatisable (compte premium, téléchargement chiffré, API privée). Ces liens ne fonctionnent qu’avec un compte de l’hébergeur ou un service tiers configuré dans le client. | 9 |

Un lien vers un domaine inconnu reste proposé tel quel, sans promesse : le client l’ouvre et constate.

## Les extensions de sources

Une extension est un dossier (`manifest.json` + `plugin/`) installé dans `data/sources`. Elle déclare une ou plusieurs sources ; GameSourceHub fait le reste (regroupement, identités, images, liens, catalogues).

| Action | Dans la console | En ligne de commande |
| --- | --- | --- |
| Lister | Sources → Extensions de sources | `python -m app.source_packages list` |
| Exporter une source | Réglages de la source → Exporter l’extension | `python -m app.source_packages export ID` |
| Exporter une sélection | Cocher, puis Exporter la sélection | `python -m app.source_packages export ID ID …` |
| Exporter tout | Exporter toutes les sources | `python -m app.source_packages export-all` |
| Importer (`.gshsource` ou `.zip`) | Importer, avec le jeton d’installation | `python -m app.source_packages import FICHIER [--replace] [--settings missing\|all\|none]` |
| Retirer | Retirer | `python -m app.source_packages remove ID` |
| Prendre en compte un changement | Recharger les extensions | `python -m app.source_packages reload` |

- **Ce qu’un export contient** : le code de l’extension, ses traductions et ses réglages, **jamais les réglages secrets** (mots de passe, cookies, jetons). Une source exportée seule emporte les bibliothèques dont elle a besoin.
- **Bibliothèques** : du code partagé par plusieurs sources, dans une extension à part (`kind: library`), chargée avant celles qui l’utilisent et impossible à retirer tant qu’elle sert.
- **Renommer** : chaque source peut prendre le nom de son choix dans la console. Ce nom est aussi celui que voient GameDeck et ROMDeck (réponses de l’API, catalogues téléchargés et publiés) ; les identifiants (`source_id`, identifiants de version) ne changent pas, les jeux installés gardent donc leur source. Le nom choisi voyage avec l’export.
- **Sites à compte** : une source peut proposer « Se connecter » ; on saisit son propre compte une fois, GameSourceHub garde la session à jour à chaque scan et n’enregistre pas le mot de passe. Quand le formulaire du site demande un CAPTCHA, la console l’affiche et c’est la personne qui y répond : GameSourceHub ne le résout jamais à sa place.
- **Sécurité** : importer installe du code qui s’exécute sur le serveur. L’import par la console reste fermé tant que `GSH_SOURCE_INSTALL_TOKEN` (ou la protection `GSH_AUTH_TOKEN`) n’est pas défini ; la ligne de commande reste possible.

→ **[Écrire une source](docs/SOURCES.md)** : structure, manifeste, classe de source, SDK, bibliothèques, connexion à un compte, résolution au clic, routes d’API, tests, traductions.

## La console : rubriques et langues

| Groupe | Page | Pour quoi faire |
| --- | --- | --- |
| Suivi | **Vue d’ensemble** | Santé du serveur, des sources et des clients |
| | **Tâches & journaux** | Suivre un scan, comprendre un échec, annuler |
| | **Santé des sources** | Contrôler chaque source et la qualité de ses données |
| Collecte | **Sources** | Solveur Cloudflare ; configurer chaque source, lancer un scan ; installer, exporter, importer, renommer les extensions |
| | **Automatisation** | Planifier les scans, sans doublon ni chevauchement avec une source déjà occupée |
| Catalogue | **Catalogue** | Parcourir les fiches comme les clients · Identités (jeux PC et consoles) · BIOS & firmwares · Réglages |
| Clients | **Clients & API** | Intégration GameDeck, URL publiques, catalogues fédérés, journal des requêtes |
| Publication & administration | **Exports** | Produire et reconstruire les catalogues, puis les publier |
| | **Publication** | Publier les catalogues, mettre à jour GameSourceHub |
| | **Sauvegardes & maintenance** | Sauvegarder et restaurer, purger, garde-fous, diagnostic |

**Langues.** La console est écrite en français et traduite en anglais dans le navigateur. Au premier affichage, elle suit la langue du navigateur, qui suit en général celle du système : **français si elle est française, anglais sinon**. Les boutons **FR / EN** en haut à droite changent la langue, mémorisée sur ce navigateur. Les nombres, dates et tailles suivent la langue choisie. Les titres de jeux et les données des sources ne sont pas traduits ; une extension peut fournir l’anglais de ses propres textes (`i18n/en.json`).

## Installation

**Avec Docker** (recommandé) :

```bash
# 1. Récupérer le ZIP source de la dernière release et vérifier son empreinte
sha256sum -c GameSourceHub-vX.Y.Z-source.zip.sha256
unzip GameSourceHub-vX.Y.Z-source.zip -d GameSourceHub && cd GameSourceHub

# 2. Choisir un mot de passe d’administration (fichier .env privé)
echo "GSH_AUTH_TOKEN=$(openssl rand -hex 24)" > .env

# 3. Construire et démarrer
docker compose build
docker compose up -d
```

Ouvrir **http://localhost:8787** : le jeton sert de mot de passe, le nom d’utilisateur est libre. Les dossiers `data/` et `exports/` contiennent toutes les données, extensions comprises ; ils doivent être conservés lors des mises à jour.

Dans le conteneur, le serveur tourne sous un utilisateur dédié (10001), pas en root ; le journal du conteneur est borné et un plafond de mémoire est proposé (`GSH_MEMORY_LIMIT`).

**Installer une première source** : Sources → Extensions de sources → Importer un fichier `.gshsource`. Ou, en ligne de commande, avec l’exemple du dépôt :

```bash
(cd docs/examples/example-json-feed && zip -r /tmp/example-json-feed.gshsource .)
docker compose cp /tmp/example-json-feed.gshsource gamesourcehub:/tmp/
docker compose exec -u 10001:10001 gamesourcehub python -m app.source_packages import /tmp/example-json-feed.gshsource
```

puis « Recharger les extensions » dans la console.

→ [Installation complète, reverse proxy et mises à jour](docs/INSTALLATION.md) · [Exploitation](docs/EXPLOITATION.md)

**En développement** :

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
GSH_ROOT="$PWD/.local-state" uvicorn app.main:app --host 127.0.0.1 --port 8787
```

Python seul ne fournit pas les outils natifs installés par l’image Docker, notamment Chromium et aria2. `GSH_SOURCES_DIR` peut désigner un dossier d’extensions en cours d’écriture, chargé en plus de `data/sources`.

## Configuration et sécurité

Les principales variables (liste complète : [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md)) :

| Variable | Rôle |
| --- | --- |
| `GSH_AUTH_TOKEN` | Mot de passe de la console et des API d’administration. **À définir avant toute exposition réseau.** |
| `GSH_SOURCE_INSTALL_TOKEN` | Ouvre l’import d’extensions depuis la console (sinon : ligne de commande seulement). |
| `GSH_IGDB_CLIENT_ID` · `GSH_IGDB_CLIENT_SECRET` | Application Twitch Developer pour IGDB (identités, jaquettes, classements). |
| `GSH_STEAM_WEB_API_KEY` | Clé Steam Web API, facultative, pour l’index Steam complet. |
| `GSH_DISCOVERY_PUBLIC_URL` · `GSH_RESOLVER_PUBLIC_URL` | URL publiques annoncées aux clients (HTTPS). |
| `GSH_PUBLIC_DISCOVERY` · `GSH_PUBLIC_MEDIA` · `GSH_PUBLIC_RESOLVER` | Lecture publique, sans jeton, des API destinées aux clients. |
| `GSH_MEDIA_CACHE_MAX_GIB` | Quota du cache d’images. |
| `GSH_MEMORY_LIMIT` · `GSH_MEMORY_SWAP_LIMIT` | Plafonds mémoire du conteneur. |
| `GSH_BROWSER_SLOTS` | Nombre de navigateurs Chromium ouverts en même temps (3 par défaut). |

Les secrets (jetons, mots de passe, cookies) restent dans `.env` et dans la base de l’instance ; ils ne partent jamais avec une extension exportée. Pour signaler un problème de sécurité : [SECURITY](docs/SECURITY.md), sans publier de secret.

## L’API en 30 secondes

```bash
curl http://localhost:8787/healthz                                   # santé
curl http://localhost:8787/api/discovery/bootstrap                   # boutique PC : capacités et révision
curl 'http://localhost:8787/api/discovery/games?q=carrion'           # chercher un jeu PC
curl http://localhost:8787/api/rom-discovery/bootstrap               # boutique ROM : capacités et révision
curl 'http://localhost:8787/api/rom-discovery/games?platform=snes'   # parcourir une console
curl 'http://localhost:8787/api/rom-discovery/system-assets?platform=ps2'   # BIOS et firmwares
curl 'http://localhost:8787/api/rom-discovery/games/<id>/supplements'      # mises à jour et DLC d’un jeu
```

Un client commence par le **bootstrap**, suit les chemins annoncés et renvoie la **révision** reçue pour paginer et choisir de façon cohérente. La documentation interactive est servie sous `/docs` (OpenAPI).

→ [API et intégrations](docs/CLIENT_API.md) · [Discovery PC](docs/DISCOVERY_STORE_API.md) · [Contenu ROM](docs/ROM_CONTENT_API.md) · Contrat clients (journal vivant)

**Un catalogue sans extension.** On peut aussi produire, avec son propre outil, un catalogue que GameDeck lit comme s’il venait de GameSourceHub : [format et exemple](docs/CUSTOM_CATALOG_SOURCE.md) · [écarts avec l’export de GameSourceHub](docs/CUSTOM_CATALOG_SOURCE.md#différences-avec-l-export-de-gamesourcehub).

## Ce que GameSourceHub vérifie, et ce qu’il ne vérifie pas

| Information | Ce qu’elle garantit |
| --- | --- |
| **Fournisseur certifié** | GameSourceHub est le fournisseur de confiance configuré pour ces clients |
| **Lien prêt** (`ready`) | La réponse est le fichier ; une page ou une liste de miroirs n’est jamais annoncée prête |
| **Empreinte et taille** | Elles portent sur les octets désignés : un hash d’archive n’est pas celui de son contenu |
| **Compatibilité** | Elle dépend de l’émulateur, de sa version, de la région et du jeu ; le client la confirme en lançant |

Une valeur inconnue reste inconnue : aucune taille, version ou empreinte n’est inventée.

## Comment ça s’articule

```mermaid
flowchart LR
  subgraph Extensions
    S1[Sources PC]
    S2[Sources ROM]
  end
  subgraph Références
    S3[IGDB · Steam · libretro]
    S4[RetroBIOS · MAME]
  end
  Extensions --> G((GameSourceHub))
  Références --> G
  G -->|Discovery PC| D[GameDeck]
  G -->|Discovery ROM · BIOS · cores| R[ROMDeck]
  D --> L[Installation et lancement sur la console]
  R --> L
```

| Projet | Rôle |
| --- | --- |
| **GameSourceHub** | Collecter, rapprocher, enrichir, vérifier les liens, publier les catalogues et les contrats |
| **GameDeck** | Boutique PC : choisir une méthode, la résoudre, installer et lancer |
| **ROMDeck** | Boutique consoles : préparer l’émulateur et ses dépendances, installer et lancer |

## Le dépôt

```text
app/                  application FastAPI
  plugins/            SDK des extensions de sources (aucune source livrée)
  source_packages.py  chargement, export, import et traductions des extensions
  services/           identités, Discovery, médias, liens, BIOS, contrats clients
  static/             console : scripts, styles, dictionnaire anglais (i18n_en.js)
  static/brand/       logo et icône
  templates/          page de la console
docs/                 guides, références d’API, notes de contrat par version (français et anglais)
  examples/           extension de source d’exemple (flux JSON)
  images/             captures du README
deployment/           exemples ARM64, systemd et script de lancement
tools/                utilitaires, dont la page des hébergeurs
bootstrap.py          lanceur et activation des versions
Dockerfile · docker-compose.yml · requirements.txt
```

Les secrets, données d’instance, extensions installées, téléchargements et sauvegardes ne font pas partie du dépôt.

## Contribuer

[CONTRIBUTING](docs/CONTRIBUTING.md) décrit la préparation et les validations attendues ; [docs/README.md](docs/README.md) recense toute la documentation.

## Licence et provenance

Ce dépôt ne publie pas encore de licence générale pour le code de GameSourceHub. Les composants et métadonnées tiers gardent leurs propres licences et notices : [Provenance et licences](docs/PROVENANCE_ET_LICENCES.md). L’extension d’exemple (`docs/examples/example-json-feed`) est sous licence MIT.

---

<p align="center"><sub>GameSourceHub · <a href="https://github.com/GaetRekt/GameSourceHub">GaetRekt/GameSourceHub</a> · <a href="docs/README.md">Documentation</a> · <a href="CHANGELOG.md">Changelog</a> · <a href="README.en.md">English</a></sub></p>
