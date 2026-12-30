# API et intégrations

**Français** · [English](CLIENT_API.en.md) · [Sommaire](README.md) · [Architecture](ARCHITECTURE.md)

Cette page donne la vue d’ensemble de l’API que lisent les clients (GameDeck pour les jeux PC,
ROMDeck pour les consoles) : où commencer, dans quel ordre appeler les routes, et comment réagir aux
erreurs. La liste complète des routes et de leurs paramètres est servie par l’instance elle-même, dans
`/docs` et `/openapi.json`.

## Choisir le bon domaine

| Besoin | Point d’entrée |
| --- | --- |
| Santé et version | `GET /healthz` |
| Boutique PC | `GET /api/discovery/bootstrap` |
| Boutique consoles | `GET /api/rom-discovery/bootstrap` |
| Besoins BIOS, firmwares et clés | `GET /api/rom-discovery/system-assets` |
| Sources des métadonnées système | `GET /api/rom-discovery/system-sources` |
| Couverture des profils d’émulateurs | `GET /api/rom-discovery/system-emulators` |
| Couverture par console | `GET /api/rom-discovery/platform-coverage` |
| Émulateurs autonomes connus | `GET /api/rom-discovery/standalone-emulators` |
| Cœurs installables référencés | `GET /api/rom-discovery/core-components` |
| Résolution des liens et hébergeurs connus | `GET /api/download-resolver/capabilities` |
| Images | `GET /api/media/capabilities` |

Les capacités renvoient les chemins à suivre. Ne pas construire un protocole client à partir du seul
nom affiché d’une source : il peut être renommé dans la console, alors que les identifiants
(`source_id`, `sourceIdentity.id`, identifiants de release) ne changent pas.

## Parcours PC et consoles

1. Lire le bootstrap et conserver ses capacités et révisions (`catalogRevision`, `systemCatalogRevision`).
2. Suivre les chemins `home`, `games`, `facets` ou `families` et paginer avec `limit`/`offset`.
3. Choisir la fiche, puis sa console ou son édition, sa source et sa release.
4. Demander l’unité de téléchargement de cette release (`/api/store-downloads/releases/{id}` ou
   `/api/rom-store-downloads/releases/{id}`) avec les identifiants et révisions annoncés.
5. Résoudre les liens si nécessaire (`POST /api/download-resolver/resolve`), puis appliquer
   consentement, téléchargement, vérification et installation côté client.

Le catalogue complet reste disponible pour les usages qui en ont besoin, mais il n’est pas nécessaire
pour parcourir Discovery. Une carte affichable ou un lien bien formé n’est pas une installation
prête : l’état réel est décrit par la readiness et par la résolution.

## Fichiers système pour ROMDeck

| Route | Contrat |
| --- | --- |
| `GET /api/rom-discovery/system-assets` | Liste séparée, filtres console, émulateur, source et type ; versions et dates |
| `GET /api/rom-store-downloads/system-assets/{requirement_id}` | Candidats d’acquisition et préparation locale |
| `GET /api/rom-discovery/system-assets/{requirement_id}/import-contract` | Import lié à l’émulateur, sa version, l’adaptateur et le packaging |
| `GET /api/rom-discovery/system-assets/{requirement_id}/acquisition-references` | Archives reliées au fichier recherché, à inspecter localement |
| `GET /api/rom-store-downloads/core-components/{component_id}` | Préflight d’un cœur pour une architecture, une ABI et un packaging |

Le contexte comprend selon la route `platform`, `emulator`, `emulator_version`, `adapter_id`,
`packaging` et `system_revision`. Les alias documentés sont normalisés (par exemple `ryubing` vers
`ryujinx` pour les métadonnées), sans qu’un alias vaille certification d’exécution.

Les références d’archive sont dédupliquées par URL exacte, avec tous leurs plans de source. Le plan
d’une archive est générique ; le contrat d’import reste celui de l’émulateur demandé.

## Erreurs et état inconnu

| Réponse | Action du client |
| --- | --- |
| 401 | Vérifier l’authentification et l’accès public demandé |
| 404 | Référence absente ; actualiser la sélection si elle est ancienne |
| 409 avec `refreshRequired` | Rafraîchir capacités et révision, puis refaire le choix |
| 409 `system_acquisition_unavailable` | Pas de fichier direct ; suivre `acquisitionArchiveReferencesPath` s’il est présent, ou importer localement |
| 503 `index_preparing` et `Retry-After` | Index en préparation (éventuellement différé par d’autres gros travaux) : réessayer après le délai, sans effacer le dernier état valide |
| `browser_busy` avec `retry_after_seconds` | Navigateur du serveur momentanément occupé ; ce n’est pas un échec du lien |
| `unknown` ou `null` | Information non connue ; inspection locale ou choix explicite nécessaire |

Garder les contrôles d’identité, de taille et d’empreinte, de format, de chemins et de destination.
Pour une clé importée par l’utilisateur, aucune empreinte universelle n’est exigible : le contrat
décrit la syntaxe, les noms requis et les vérifications locales. La génération minimale requise par
un jeu ne se déduit ni de sa date, ni du nom d’une archive.

Une réponse d’erreur porte un identifiant de trace (`traceId`, en-tête `X-GSH-Trace-Id`) ; `GET /api/client-activity/traces/{trace_id}` donne le
détail d’un appel côté serveur (voir la note 0.1.288 ci-dessous).

## Signaler un lien mort

`POST /api/link-reports` permet à un client de signaler un lien qui ne fonctionne pas. GameSourceHub
revérifie le lien et relit la page de la source avant de l’exclure ; il ne se fie jamais au seul
signalement. Un lien exclu disparaît des catalogues publiés en quelques minutes, sans reconstruction
complète, et revient de même s’il fonctionne de nouveau. Le détail du contrat est dans le
journal des contrats clients.

## Source personnalisée

Un tiers peut produire, avec son propre outil, un catalogue que GameDeck lit comme s’il venait de
GameSourceHub : voir [Source personnalisée](CUSTOM_CATALOG_SOURCE.md), qui relève aussi les
différences avec l’export de GameSourceHub.

## Notes de contrat détaillées

Ces notes décrivent en détail des parties du contrat introduites avant le journal des contrats
clients. Les évolutions ultérieures sont dans le journal.

| Sujet | Note |
| --- | --- |
| Sélection d’une release PC sans le catalogue complet | 0.1.246 |
| Provenance des releases PC (`sourceIdentity`) | 0.1.248 |
| Domaine d’exécution des versions | 0.1.262 |
| Profils et imports d’émulateurs | 0.1.269 |
| Versions et dates des fichiers système | 0.1.274 |
| Archives système reliées aux besoins | 0.1.275 |
| Filtres de disponibilité ROM (`has_candidates`, `available_only`) | 0.1.277 |
| Modes de lancement, contrôles et diagnostic des relais | 0.1.280 |
| Préparation de l’acquisition des jeux console ; pour « Avec version candidate », utiliser `has_candidates=true&available_only=false` | 0.1.281 |
| Autorisation d’installation console | 0.1.282 |
| Formats ROM et inspection d’archives | 0.1.283 |
| Cœurs et systèmes historiques | 0.1.285 |
| Diagnostic des appels : traces, opérations, codes d’erreur | 0.1.288 |
| Compléments ROM (mises à jour, DLC) : sélection et acquisition séparées | 0.1.293 |
| Étape humaine (CAPTCHA) côté PC, imports système locaux, mises à jour liées à une base | 0.1.295 |
