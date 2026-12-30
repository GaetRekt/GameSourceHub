# Documentation de GameSourceHub

**Français** · [English](README.en.md) · [← Retour au projet](../README.md)

Chaque document existe en français (`NOM.md`) et en anglais (`NOM.en.md`), avec en tête un lien vers l’autre.

## Commencer

| Besoin | Guide |
| --- | --- |
| Découvrir le projet : ce qu’il fait, ce qu’il ne fait pas, captures | [README](../README.md) · [README in English](../README.en.md) |
| Installer une instance, la configurer, la mettre à jour | [Installation](INSTALLATION.md) |
| Connaître toutes les variables d’environnement | [Environnement](ENVIRONMENT.md) |
| Comprendre le code, les données et les flux | [Architecture](ARCHITECTURE.md) |
| Surveiller, diagnostiquer, dépanner | [Exploitation](EXPLOITATION.md) |
| Écrire, exporter, importer ou traduire une source | [Écrire une source](SOURCES.md) · [extension d’exemple](examples/example-json-feed/README.md) |
| Savoir quels hébergeurs de liens sont gérés | Hébergeurs de liens |
| Modifier le code et lancer les tests | [Contribution](CONTRIBUTING.md) |
| Signaler un problème de sécurité | [Sécurité](SECURITY.md) |
| Connaître les licences et la provenance des données | [Provenance et licences](PROVENANCE_ET_LICENCES.md) |

## Intégrer un client

| Sujet | Référence |
| --- | --- |
| Vue d’ensemble des routes et des contrats | [API et intégrations](CLIENT_API.md) |
| Boutique PC : Discovery, fiches, releases | [Discovery PC](DISCOVERY_STORE_API.md) |
| Consoles et ROM : types de contenu, fiches, variantes | [Contenu ROM](ROM_CONTENT_API.md) |
| Fichier catalogue exporté | [Contrat du catalogue](CATALOG_CLIENT_CONTRACT.md) |
| Téléchargements en plusieurs parties et miroirs | [Multipart](MULTIPART_GAMEDECK_API.md) |
| Produire son propre catalogue avec un autre outil | [Source personnalisée](CUSTOM_CATALOG_SOURCE.md) |
| Changements de contrat, version par version depuis la 0.1.311 | Journal des contrats clients |

Les capacités annoncées par l’API (`/api/discovery/bootstrap`, `/api/rom-discovery/bootstrap`) font foi pour l’instance interrogée. Une note de version décrit l’état au moment de sa publication ; elle ne remplace pas les guides ci-dessus.

## Notes de contrat par version

Notes plus anciennes que le journal des contrats clients, gardées parce qu’elles décrivent en détail un contrat encore en vigueur. Classées de la plus récente à la plus ancienne.

| Version | Note |
| --- | --- |
| 0.1.295 | Étape humaine (CAPTCHA) côté PC, imports système locaux et mises à jour liées à une base |
| 0.1.293 | Compléments ROM (mises à jour, DLC) : sélection et acquisition séparées |
| 0.1.288 | Diagnostic des appels : traces, opérations et codes d’erreur |
| 0.1.285 | Cœurs libretro et systèmes historiques |
| 0.1.283 | Formats ROM, inspection d’archives et dépendances |
| 0.1.282 | Autorisation d’installation des jeux console |
| 0.1.281 | Acquisition des jeux console (`gameAcquisition`) |
| 0.1.280 | Modes de lancement, contrôles et diagnostic des relais |
| 0.1.277 | Filtres de disponibilité ROM et BIOS facultatifs |
| 0.1.275 | Archives système reliées aux besoins |
| 0.1.274 | Versions, dates et contraintes des fichiers système |
| 0.1.269 | Prérequis et imports des émulateurs |
| 0.1.262 | Domaine d’exécution des versions et contrats GameDeck / ROMDeck |
| 0.1.248 | Provenance des releases PC (`sourceIdentity`) |
| 0.1.246 | Choisir une release PC sans charger tout le catalogue |

## Historique et composants tiers

- [Journal des modifications](../CHANGELOG.md) : toutes les versions.
- [Notices tierces](notices/) et [composants tiers](third-party/).
