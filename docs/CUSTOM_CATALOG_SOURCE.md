# Créer sa propre source de catalogue pour GameDeck, sans GameSourceHub

**Français** · [English](CUSTOM_CATALOG_SOURCE.en.md) · [Sommaire](README.md) · [API et intégrations](CLIENT_API.md)

> Cette page reprend la référence du format tenue dans le dépôt GameDeck
> (`docs/CATALOG_SOURCE_FORMAT.md`). GameDeck est le lecteur de ce format : en cas d’écart, sa page
> et son validateur font foi. GameSourceHub produit le même format (`gamesourcehub-manifest-v1`) et y
> ajoute des services qu’un simple fichier ne peut pas offrir, listés plus bas ; les
> [différences avec son export](#différences-avec-l-export-de-gamesourcehub) sont relevées en fin de page.
>
> Le validateur `scripts/validate_source_manifest.py`, les exemples `docs/examples/source-*.json` et
> les pages liées (`CREATE_SOURCE.md`, `SOURCE_SERVICE_ENTRYPOINTS.md`) se trouvent dans le
> [dépôt GameDeck](https://github.com/GaetRekt/GameDeck).

Cette page décrit, champ par champ, le fichier JSON qu'un outil tiers doit produire pour que
GameDeck affiche et installe ses jeux **comme s'ils venaient de GameSourceHub**, sans exploiter
ce service. Elle est tirée du code qui lit ces fichiers (`gamedeck/providers/gamesourcehub_row.py`,
`gamesourcehub_rich.py`, `gamesourcehub_transport.py`) : un champ absent d'ici n'est pas lu.

[Guide pas à pas et exemples](https://github.com/GaetRekt/GameDeck/blob/main/docs/CREATE_SOURCE.md) · [Exemple complet](https://github.com/GaetRekt/GameDeck/blob/main/docs/examples/source-complete.json) ·
[Multipart](https://github.com/GaetRekt/GameDeck/blob/main/docs/examples/source-multipart.json) · [Cas réel SuperTux](https://github.com/GaetRekt/GameDeck/blob/main/docs/examples/source-supertux-official.json)

## En une minute

1. Produire **un fichier JSON UTF-8** de la forme ci-dessous, une entrée de `items` par release
   téléchargeable.
2. Le publier en **HTTPS** (fichier brut, pas une page HTML).
3. Le contrôler : `python3 scripts/validate_source_manifest.py mon-catalogue.json`.
4. L'ajouter dans **GameDeck → Sources**, tester, puis synchroniser le catalogue.

Ne jamais écrire dans les fichiers internes de GameDeck (`catalog.json`, `library.json`, index
SQLite) : ils sont reconstruits à chaque synchronisation à partir des sources.

```json
{
  "schema": "gamesourcehub-manifest-v1",
  "generatedAt": "2026-11-15T12:00:00Z",
  "source": "mon-catalogue-pc",
  "sourceName": "Mon catalogue PC",
  "items": [
    {
      "id": "mon-jeu-linux-1.2.0",
      "title": "Mon Jeu",
      "version": "1.2.0",
      "platforms": ["linux"],
      "description": "Texte de présentation.",
      "genres": ["Platformer"],
      "size_bytes": 299903480,
      "release_date": "2026-03-15T06:04:25Z",
      "artwork": {
        "cover": "https://exemple.org/mon-jeu/cover-600x900.jpg",
        "hero": "https://exemple.org/mon-jeu/hero-1920x620.jpg",
        "header": "https://exemple.org/mon-jeu/header-460x215.jpg"
      },
      "uris": [
        {
          "url": "https://exemple.org/mon-jeu/MonJeu-1.2.0.AppImage",
          "kind": "direct",
          "filename": "MonJeu-1.2.0.AppImage",
          "size_bytes": 299903480,
          "checksum": "sha256:8f6f083d073600b56e20dfe7d880da3199a6dfaa318669ef1a2e132927f2d761"
        }
      ]
    }
  ]
}
```

## Enveloppe

| Champ | Type | Obligatoire | Rôle |
|---|---|---|---|
| `schema` | texte | oui | Exactement `gamesourcehub-manifest-v1`. Le nom désigne le format, pas le logiciel. |
| `items` | liste | oui | Les releases. Une liste vide est valide. |
| `source` | texte | conseillé | Identifiant stable de l'origine, repris par les entrées qui n'en donnent pas. |
| `sourceName` | texte | conseillé | Nom lisible de l'origine. |
| `generatedAt` | date ISO 8601 | conseillé | Date de génération du fichier. |
| `discoveryService` | objet | non | Seulement si un vrai serveur compatible existe, voir plus bas. |

## Une entrée de `items` = une release

### Identité

| Champ | Type | Rôle |
|---|---|---|
| `id` | texte | **Obligatoire et stable.** Identifie cette release d'une synchronisation à l'autre ; le changer fait perdre le lien avec un jeu déjà installé. |
| `title` | texte | **Obligatoire.** Nom du jeu, sans version ni nom de repack. |
| `version` | texte | Version de la release. Sert à proposer les mises à jour. |
| `source` | texte | Origine de cette release, si elle diffère de celle de l'enveloppe. La garder identique d'une version à l'autre pour que la mise à jour reste sur la même origine. |
| `platforms` | liste de textes | `windows`, `linux`… Les plateformes réelles du fichier. |
| `steam_appid` | entier | Identifiant de la **fiche Steam du vrai jeu**, uniquement s'il est certain. Active la jaquette, les actualités, les amis et le badge « Installé » de Découvrir. Ne jamais le deviner. |
| `canonical_game_id` | texte | Identifiant commun à toutes les releases d'un même jeu (par exemple `pc:igdb:154633`). Sans lui, le regroupement se fait sur le titre. |
| `canonical_title`, `display_title` | texte | Titre de référence et titre d'affichage, si le `title` de la release est moins propre. |
| `external_ids` | objet | Identifiants externes en texte, par exemple `{"igdb_id": "154633"}`. |
| `page_url` | URL | Page publique de la release. |

Plusieurs entrées portant le même jeu (même `canonical_game_id`, sinon même titre) forment **une
seule fiche** dans le catalogue, avec le choix de la release à l'installation.

### Présentation

| Champ | Type | Rôle |
|---|---|---|
| `description` | texte | Présentation (16 000 caractères au plus). |
| `genres`, `developers`, `publishers` | listes de textes | Affichés sur la fiche ; `genres` alimente le filtre Genre. |
| `release_date`, `published_at`, `updated_at` | dates ISO 8601 | Sortie du jeu, publication et dernière modification de la release. |
| `size_bytes` | entier | Taille à télécharger. `size_text` peut donner un libellé. |
| `artwork` | objet | Images HTTPS, voir le tableau suivant. |
| `screenshots` | liste d'URL HTTPS | Captures pour l'onglet Médias (24 au plus). |
| `languages` | liste de textes | Langues de la release. |
| `multiplayer`, `coop` | booléens | À ne renseigner que si c'est su ; absent signifie « inconnu », pas « non ». |
| `game_modes`, `themes`, `franchises`, `collections`, `player_perspectives`, `alternative_names` | listes de textes | Informations de fiche et aide à la recherche (`alternative_names`). |
| `language_supports` | liste d'objets | `{"language": "Français", "locale": "fr-FR", "support_type": "Interface"}` ; une ligne par couple langue/type. |
| `websites` | liste d'objets | `{"url": "https://…", "type": "official"}`. |
| `videos` | liste d'objets | `{"video_id": "…", "name": "Bande-annonce"}`. |
| `multiplayer_details` | objet | Booléens `campaigncoop`, `dropin`, `lancoop`, `offlinecoop`, `onlinecoop`, `splitscreen`, `splitscreenonline` ; entiers `offlinecoopmax`, `offlinemax`, `onlinecoopmax`, `onlinemax`. |
| `rating`, `aggregated_rating`, `total_rating` et leurs `_count` | nombres | Notes sur 100. |

Ces champs peuvent aussi être placés dans un objet `extra` de l'entrée ; la valeur de l'entrée
l'emporte.

### Images

| `artwork.` | Format conseillé | Où elle sert |
|---|---|---|
| `cover` | **Verticale**, 600×900 | Tuiles du catalogue et de la bibliothèque. |
| `hero` | Paysage large, 1920×620 | Bandeau de la fiche. |
| `header` | Paysage, 460×215 | Capsule de la fiche et repli. |
| `logo` | PNG transparent | Logo de la fiche Steam. |
| `icon` | Carrée | Notifications et raccourci. |

URL HTTPS directes vers des JPEG ou PNG. **Fournir une vraie `cover` verticale** : si `cover`
est une image horizontale (un logo-titre, une capture), la tuile la montre entière sur fond de
`hero` ou de `header`, ce qui reste lisible mais n'est pas une jaquette. Sans aucune image, la
tuile affiche le titre.

### Fichiers à télécharger : `uris`

`uris` est une liste. Chaque élément est une URL en texte ou, de préférence, un objet :

| Champ | Type | Rôle |
|---|---|---|
| `url` | texte | **Obligatoire.** `https://…` (fichier final), `https://….torrent` ou `magnet:?…`. |
| `kind` | texte | `direct`, `torrent`. Indicatif : le transport est déduit de l'URL. |
| `filename` | texte | Nom réel du fichier, indispensable pour un multipart (`jeu.7z.001`, `jeu.7z.002`…). |
| `size_bytes` | entier | Taille de ce fichier. |
| `checksum` | texte | `sha256:<64 hex>` (ou `sha512:`). Vérifié après le téléchargement. |
| `label` | texte | Libellé de la méthode dans le choix d'installation. |
| `host` | texte | Nom de l'hébergeur, affiché. |

Règles :

- Une URL directe doit rendre **le fichier lui-même**. Une page d'attente, de publicité ou de
  CAPTCHA n'est pas installable depuis un simple fichier JSON.
- Plusieurs méthodes pour **le même contenu** (un direct et un torrent) peuvent coexister.
- Un multipart liste **toutes** ses parties, dans l'ordre, avec leurs noms réels.
- Ne pas présenter deux fichiers différents comme deux miroirs.
- Une entrée sans `uris` installable est affichée mais ne peut pas être installée.

## Ce que GameDeck fait du fichier

| Fonction | Avec ce seul fichier | Demande en plus un serveur |
|---|---|---|
| Catalogue, recherche, filtres Source/Genre | oui | — |
| Fiche : description, images, captures, dates, langues | oui | — |
| Choix de la release, téléchargement direct ou torrent, vérification, installation | oui | — |
| Mises à jour d'un jeu installé (nouvelle entrée du même jeu, `version` plus récente, même `source`) | oui | — |
| Raccourci Steam, jaquettes Steam, actualités, amis | oui si `steam_appid` est exact | — |
| Accueil Découvrir | accueil local, tiré du catalogue | collections éditoriales, recommandations, facettes |
| Liens à résoudre (hébergeurs avec attente, CAPTCHA, conteneurs) | non | service de résolution |
| Catalogue étendu des launchers communautaires | profils locaux seulement | registre de launchers |

Les services de la colonne de droite sont annoncés par `discoveryService.baseUrl`, qui doit
pointer vers un serveur HTTPS **respectant réellement** les contrats consommés par GameDeck
(`capabilities`, `home`, `games`, `facets`, `metadata`, résolution, launchers). Les décrire dans le
JSON sans serveur ne crée pas la fonction : voir [points d'entrée de service](https://github.com/GaetRekt/GameDeck/blob/main/docs/SOURCE_SERVICE_ENTRYPOINTS.md).


## Sécurité et limites

- La source fournit des données et des fichiers. Aucun champ n'est exécuté : pas de commande,
  de script ni d'option de lancement.
- Seules les URL `https://` (et `magnet:` pour un torrent) sont installables ; une image ou une capture qui n'est pas en `https://` est ignorée.
- Les textes sont bornés (titres 512, descriptions 16 000, URL 8 192 caractères) et les listes
  tronquées ; un champ de type inattendu est ignoré, pas converti.
- Un fichier de plusieurs dizaines de Mo est accepté, mais chaque synchronisation le relit en
  entier : préférer une entrée par release réellement proposée.

## Contrôler son fichier

```bash
python3 scripts/validate_source_manifest.py mon-catalogue.json          # résumé lisible
python3 scripts/validate_source_manifest.py --json mon-catalogue.json   # pour un outil
```

Le validateur ne fait aucune requête réseau. Il signale en **erreur** ce qui empêche la lecture
ou l'installation (schéma, `id` ou `title` manquant, `id` en double, URL non HTTPS) et en
**avertissement** ce qui dégrade le résultat (pas de jaquette verticale déclarée, pas de taille,
pas d'empreinte, release sans fichier). Code de sortie 1 s'il y a une erreur.

## Différences avec l’export de GameSourceHub

La référence ci-dessus décrit ce qu’un tiers doit écrire. L’export de GameSourceHub
(`exports/unified/catalog.json`) suit le même schéma, avec quelques différences à connaître.

**Identifiant d’une entrée.** La référence et le validateur exigent `id`. GameSourceHub écrit
`release_id`, jamais `id`. Or le lecteur de GameDeck construit l’identifiant d’une release à partir
de `release_id`, sinon du premier `uri_ids`, sinon d’une empreinte qui inclut la **position de
l’entrée** dans `items` : il ne lit pas `id`. Un catalogue tiers qui ne donne que `id` perd donc le
lien avec les jeux installés dès qu’une entrée est retirée ou déplacée. En attendant que GameDeck lise
`id`, écrire **les deux** champs, avec la même valeur stable.

**Écrits par la référence, absents de l’export de GameSourceHub :**

| Champ | Explication |
|---|---|
| `id` | Voir ci-dessus : GameSourceHub écrit `release_id`. |
| `sourceName` (enveloppe du catalogue unifié) | Le nom de chaque source est donné par `sourceStats` et par le champ `source` de chaque entrée. |
| `discoveryService` (enveloppe) | Les services sont annoncés par `catalogSet`, `runtimeResolver`, `downloadResolver` et `mediaService`. |
| `artwork.logo`, `artwork.icon` | Absents du catalogue PC plutôt qu’inventés. Les fiches console peuvent porter un logo, servi par l’API seulement. |
| `rating_count`, `aggregated_rating_count`, `total_rating_count` | Écrits seulement quand la source ou IGDB les fournit. |

**Écrits par GameSourceHub, absents de la référence.** La référence décrit le minimum utile à un
tiers ; GameSourceHub ajoute des champs propres au fournisseur, qu’un tiers peut omettre :
identité et provenance (`release_id`, `source_id`, `match_method`, `confidence`, `igdb_id`…),
nature du contenu (`content_kind`, `requires_base_game`, `release_variant`…), téléchargement et
lancement (`uri_ids`, `download_options`, `launch_requirements`, champs `hypervisor_*`…) et, dans
chaque `uris[]`, l’état et la résolution du lien (`link_access`, `download_readiness`,
`resolver_type`…). Leur signification est décrite dans [API et intégrations](CLIENT_API.md) et
dans le journal des contrats clients.

Pour refaire ce relevé sans rien modifier : lire les entrées de `exports/unified/catalog.json` ligne à
ligne (une entrée par ligne, deux espaces de retrait pour l’enveloppe, quatre pour `items`), réunir
les clés vues et les comparer aux noms de la première colonne des tableaux ci-dessus.
