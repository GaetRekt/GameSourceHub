# Architecture et données

**Français** · [English](ARCHITECTURE.en.md) · [Sommaire](README.md) · [API](CLIENT_API.md)

## Du site source à la boutique

```mermaid
flowchart TD
  P[Extensions de sources] --> M[Manifests des sources]
  M --> I[Normalisation et identités]
  I --> E[Enrichissement et médias]
  E --> C[Catalogues et exports]
  C --> S[Snapshots Discovery PC / ROM]
  S --> A[API paginée et plans]
  B[Métadonnées BIOS / firmwares / cores] --> A
  A --> L[Clients : acquisition, import et runtime]
```

Les sources sont des extensions installées dans `data/sources/` et chargées par `app/source_packages.py` ; le dépôt n’en livre aucune ([Écrire une source](SOURCES.md)). `app/plugins/` contient le SDK sur lequel elles s’appuient. Les services `app/services/` gèrent notamment l’identité, les projections, les médias, les liens et les contrats système. `app/main.py` et les routers exposent les API ; templates et fichiers static construisent l’interface web.

## Identités et variantes

Une fiche de jeu et une release ne désignent pas la même chose. La fiche permet de présenter le titre et ses métadonnées ; une release précise une console, une source, une région, une langue, un format et des artefacts. Les familles regroupent les éditions lorsqu’une identité IGDB confirmée le permet. Ne pas fusionner des fichiers ou des choix d’installation sur le seul titre affiché.

Les identifiants publiés, sources et révisions servent à conserver le contexte. Un filtre source peut désigner l’origine d’une variante ; le choix exact des artefacts nécessite le préflight et son contexte. Les parties d’une même archive, les miroirs et les hébergeurs sont des rôles différents.

## Données persistantes et projections

| Ensemble | Rôle |
| --- | --- |
| Manifests/catalogues sources | Conserver les résultats et leur provenance |
| État SQLite et réglages | Jobs, configuration, associations et historique applicatif |
| Index Discovery | Servir recherche, filtres et pagination ; projections dérivées |
| Registre/cache médias | Partager et réutiliser les images sans télécharger chaque fois la même ressource |
| Métadonnées système | Décrire besoins d’émulateurs, versions, fichiers et méthodes d’acquisition |
| Exports | Livrer les catalogues aux clients ou les publier |
| Santé des liens (`data/link-health.sqlite3`) | Observations récentes des liens, signalements des clients, exclusions temporaires |

La construction d’un index dérivé ne justifie pas la suppression des données sources. Les catalogues complets peuvent être volumineux : l’API paginée évite leur transfert intégral pour naviguer.

## Gros travaux et mémoire

Le serveur tient sur une petite machine parce que les travaux lourds ne s’empilent pas :

- **Contrôle d’admission** (`app/services/admission.py`). Avant de démarrer, un scan, une
  reconstruction, l’index des téléchargements ou une publication demande son tour. Il attend quand un
  travail incompatible tourne, ou quand d’autres tournent et que la mémoire disponible du conteneur ne
  suffit pas. Rien n’est interrompu. L’état se lit dans `GET /api/ops/overview` (`heavyWork`).
- **Reconstructions dans un processus enfant** (`app/services/child_build.py`). La reconstruction du
  catalogue PC, l’export console et l’instantané Discovery des consoles tournent dans un processus
  Python séparé, qui rend toute sa mémoire en se terminant. En cas de dépassement de mémoire, c’est
  lui que le noyau arrête, pas le serveur, et la reconstruction est relancée.
- **Refiltrage des liens** (`app/services/link_refresh.py`). Quand un lien entre dans une exclusion ou
  en sort, les exports publics sont refiltrés depuis leur copie non filtrée (`data/unified/`), sans
  reconstruction complète. Si une copie manque ou est périmée, le serveur revient à la reconstruction.
- **Places de navigateur** (`app/services/browser_slots.py`). Les navigateurs Chromium du serveur sont
  limités en nombre ; une place est toujours gardée pour les demandes des clients.

Dans l’image Docker, le serveur tourne sous un utilisateur sans privilèges (`10001:10001`) ; le
conteneur ne démarre en root que pour lui donner `data/` et `exports/`. Les réglages correspondants
sont dans [Environnement](ENVIRONMENT.md).

## Révisions et publication

Le client conserve `catalogRevision` pour les jeux et `systemCatalogRevision` pour les assets système. Une réponse409 peut demander un nouveau bootstrap et un nouveau choix ; ne pas réessayer silencieusement un ancien plan contre des données différentes. Les réponses de sélection/import sont privées et non mises en cache lorsqu’elles dépendent du contexte client.

## Les vérifications sont distinctes

La certification `provider_authority` exprime le fournisseur de confiance désigné. Elle ne fabrique pas un SHA256, ne prouve pas les membres d’une archive et ne teste pas un émulateur. `contentVerified`, les hashes attendus, la portée file/archive, le contexte de l’import et la readiness locale décrivent d’autres preuves.

Pour les archives de clés, le plan d’acquisition décrit la source et les limites du transfert ; le contrat d’import décrit le fichier recherché et l’émulateur cible. Leur liaison est explicite, mais la présence et la génération des clés doivent encore être inspectées localement sans transmettre leurs valeurs.
