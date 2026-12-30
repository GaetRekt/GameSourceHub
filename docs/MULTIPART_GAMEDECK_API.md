# Téléchargements en plusieurs parties et miroirs

**Français** · [English](MULTIPART_GAMEDECK_API.en.md) · [Sommaire](README.md) · [API et intégrations](CLIENT_API.md)

Une release peut demander plusieurs fichiers (les parties d’une archive) et proposer chaque fichier sur plusieurs hébergeurs (des miroirs). Cette page explique comment l’unité de téléchargement les décrit, pour qu’un client télécharge chaque partie une fois et pas chaque miroir. Contrat introduit en 0.1.237, extension additive de download-options-v1. L'unité `/api/store-downloads/releases/{release_id}` et les réponses du resolver exposent `download_options.display_contract_version=1`. Discovery capabilities annonce `downloadTopologyDisplayVersion=1` et `multipartMirrorsExplicit=true`.

## Sélection

Une option est un plan alternatif. Ses groupes `required=true` sont tous nécessaires ; dans chaque groupe `selection=one`, choisir UN candidat de `uri_ids`, jamais tous ses miroirs. `selection_policy=all_required_groups_one_candidate_each` explicite cette règle. Les groupes ont un `id` stable dans le périmètre de l'option et de la release. Le numéro `part_index` n'est pas une identité de fichier globale.

Exemple : deux groupes Partie1 et Partie2, chacun contenant un lien sur A et un lien sur B, représentent deux fichiers nécessaires et quatre candidats. Télécharger Partie1/A + Partie2/A est un plan ; télécharger les quatre candidats ferait doublon. Des tailles/hashes contradictoires bloquent la sélection automatique (`selection_blocked`, `issues`, readiness unavailable) sans supprimer les liens.

## Affichage GameDeck

Les options unitaires donnent `requiredGroupCount`, `candidateCount`, `requiresResolvedFileListing`. Chaque groupe expose displayLabel, candidateCount, candidates (références sans URL copiée), mirrorVerification. Chaque URI/target expose displayLabel, hosting et selectionGroups : optionId/groupId, partIndex/partTotal et position/nombre de candidats. Les positions servent à l'affichage, pas au cache ou à l'identité.

`hosting.entryHost` est le domaine d'entrée ; `declaredHoster` vient uniquement d'un libellé source reconnu ; `destinationHost` reste null et `requiresResolution=true` quand un conteneur doit encore être résolu. Ne pas afficher un raccourcisseur de liens comme hébergeur final ou DataNodes comme destination vérifiée sur le seul libellé. `verification=url_only` décrit une adresse, pas un fichier téléchargé. L'équivalence des octets des miroirs reste non vérifiée.

Les libellés unitaires incluent l'hôte pour distinguer les miroirs même sur les clients anciens utilisant label ; sourceLabel conserve le libellé d'origine lorsque nécessaire. Les anciens numéros de miroirs («Miroir1/2», «DataNodes1/2», etc.) sans filename étaient produits par la position des liens dans un paragraphe : ils ne prouvent pas des parties d'archive. Ces liens deviennent des alternatives de conteneurs séparées, à résoudre avant de connaître les fichiers. Un vrai filename multipart ou un marqueur source explicite Part1/2 est conservé.

## Identités et limites

Aucune URL distincte n'est supprimée sur la seule égalité du nom ou du numéro de partie. Les URL signées conservant des valeurs différentes restent distinctes ; les fragments de boutons resolver sont pris en compte. Les doublons d'identité sont éliminés dans les plans/targets et signalés par duplicateUriEntriesRemoved / duplicateTargetEntriesRemoved ; les miroirs restent présents.

release_id, canonical_game_id et uri_id restent conservés. Les nouveaux libellés/candidats/hosting n'invalident pas selectionIdentity.releaseRevision : elle ignore les champs d'affichage des groupes. Les anciens faux plans de ce type changent réellement de composition : refaire un préflight frais et conserver les fichiers déjà téléchargés ; ne pas maintenir de choix de l'ancien plan sur simple index numérique.

Les nouveaux champs détaillés sont limités aux réponses unitaires/runtime. Le catalogue complet garde des références compactes, des IDs de groupes et la politique de sélection. Les données existantes sont interprétées correctement par l'API immédiatement ; la reconstruction normale des exports met à jour la topologie du catalogue et les compteurs de l'index.

Aucune résolution à la lecture, téléchargement automatique, garantie de disponibilité ou preuve d'identité binaire. Les tailles représentent les groupes listés une fois chacun, pas la somme des miroirs ni une taille installée vérifiée. Les parties manquantes ou les conflits restent explicites.


## Détection des parties

Depuis la 0.1.239, le numéro de volet dans le titre, une saison96/97 ou une plage de versions ne sont pas des volumes. Les suffixes de véritables archives partN.rar/7z/zip et .7z.001 gardent priorité ; le titre du jeu est pris en compte pour ne pas confondre GamePart2.part1.rar avec une partie2. Le nom d'un torrent ne définit pas plusieurs transferts obligatoires. Les URI IDs restent conservés ; les plans réellement corrigés exigent un nouveau préflight.
