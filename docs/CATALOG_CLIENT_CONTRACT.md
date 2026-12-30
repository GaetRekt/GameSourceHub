# Contrat du catalogue exporté

**Français** · [English](CATALOG_CLIENT_CONTRACT.en.md) · [Sommaire](README.md) · [API et intégrations](CLIENT_API.md)

GameSourceHub publie un catalogue complet des jeux PC, au format `gamesourcehub-manifest-v1`. Les
clients peuvent le télécharger (`/download/exports/unified/catalog.json`) ou le recevoir par une
publication ; ceux qui veulent seulement parcourir la boutique et récupérer une version passent
plutôt par l’[API Discovery](DISCOVERY_STORE_API.md), qui évite ce transfert complet. Cette page
décrit où se trouvent les fichiers, comment lire leurs champs et ce que la projection client retire.

## Fichiers

| Fichier | Contenu |
| --- | --- |
| `exports/unified/catalog.json` | Catalogue client : une entrée par version (`items`), avec l’enveloppe (`catalogSet`, `runtimeResolver`, `downloadResolver`, `mediaService`, `sourceStats`…). |
| `exports/unified/catalog.index.json` | Index compact (`gamesourcehub-index-v1`) : une ligne par jeu et ses versions, sans adresse de téléchargement. |
| `data/unified/catalog.json` | Copie durable du catalogue, non filtrée par l’état des liens ; sert aux reconstructions et à la réparation des exports publics. |
| `exports/manifest/`, `exports/hydra/`, `exports/hydra-enriched/` | Exports par source. |

Les manifestes de chaque source restent complets : diagnostics de collecte, provenance et champs de
reprise y sont conservés. Le catalogue client en est une projection allégée.

Le fichier est écrit une entrée par ligne, avec deux espaces de retrait pour l’enveloppe et quatre
pour les entrées de `items`, ce qui permet de le lire en flux sans le charger entier.

## Lire les champs

- Un champ absent, `null`, une chaîne vide, une liste ou un objet vides signifient « inconnu ».
- `false` et `0` sont des réponses explicites : ils peuvent contredire ce que suggère le titre.
- Exception : `payload_platforms: []` est gardé vide exprès. Il veut dire « la source ne dit pas pour
  quel système sont ces fichiers », ce qui est différent d’un champ absent dans un catalogue ancien.
- Un champ inconnu du client doit être ignoré, pas rejeté : de nouveaux champs s’ajoutent au fil des
  versions sans changer le schéma.

## Ce que contient une entrée

| Famille | Usage côté client |
| --- | --- |
| Identité canonique, version, identifiants Steam et IGDB, confiance, ambiguïté | Regrouper les versions d’un même jeu, choisir une version, rechercher, refuser les correspondances douteuses |
| URI et leurs identifiants, options, groupes, parties, empreintes, readiness, résolveur | Choisir et télécharger ; les descripteurs de transport ne sont jamais modifiés par la projection |
| Mot de passe d’archive, tailles, langues, DLC, bonus, jeu de base requis | Extraire, installer et choisir la bonne version |
| Plateformes des fichiers (`payload_platforms`), client recommandé (`recommended_client`) | Proposer la version au bon client et pour le bon système |
| Jeu en ligne déclaré (`online_play_declared`, `online_fix_available`) | Distinguer les modes du jeu de ce que permet cette copie |
| Hyperviseur et exigences de lancement | Compatibilité et informations avant installation |
| Description, images, captures, vidéos, sites, notes et votes | Fiches, classements et navigation |
| Modes de jeu, détails multijoueur, langues, genres, thèmes, franchises, date de sortie | Filtres, recommandations et détails des fiches |
| Source et dates de collecte | Tri, fraîcheur et provenance affichée |
| Extensions inconnues non vides | Compatibilité avec les fonctions futures |

Le nom d’une source peut être changé dans la console : le catalogue porte alors le nouveau nom dans
`source`, mais les identifiants (`source_id`, `release_id`, `canonical_game_id`) ne changent pas.

L’enveloppe annonce aussi, dans `catalogSet.providerCertification`, que les jeux viennent d’un
fournisseur désigné par le propriétaire de l’instance. Cette certification ne vérifie ni les fichiers,
ni leur compatibilité : ces états restent décrits par les champs techniques de chaque version.

## Ce que la projection client retire

- Les champs racine facultatifs vides (`null`, chaînes, listes et objets vides), sauf
  `payload_platforms`. Les booléens et les nombres ne sont jamais retirés.
- Dans `extra`, les copies strictement égales à un champ racine, type compris. Les valeurs
  contradictoires sont gardées.
- Les copies d’identité égales aux champs canoniques racine ; les extensions et divergences restent
  dans `extra.identity`.
- Les diagnostics serveur listés dans `app/services/catalog_publication.py` (`SERVER_EXTRA`) :
  fournisseurs d’enrichissement, noms intermédiaires, preuves de déduction, anciens identifiants de
  flux, marqueurs de réparations passées. La liste est fermée : rien n’est retiré par préfixe.

Les champs utiles comme `protondb`, les builds Steam, les chemins de sauvegarde, les empreintes, les
instructions d’accès ou les options d’installation ne sont pas retirés.

## Liens exclus

Un lien que GameSourceHub sait mort (vérifié par lui, ou retiré de la page de la source) n’apparaît
pas dans les exports publics ; il reste dans les manifestes et dans la copie durable. Depuis la
0.1.445, un changement d’état d’un lien refiltre les exports publics depuis cette copie en quelques
minutes, sans reconstruire le catalogue. Le détail est dans le
journal des contrats clients.

## Limites

Les métadonnées riches d’un jeu sont répétées dans chacune de ses versions, pour garder le schéma que
lisent les clients existants. Le catalogue peut donc peser plusieurs centaines de Mo ; c’est la raison
de l’API Discovery et de l’unité de téléchargement par version.

Un changement de la projection ne réécrit pas les données existantes : il s’applique à la prochaine
reconstruction du catalogue.
