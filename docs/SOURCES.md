# Écrire une source

**Français** · [English](SOURCES.en.md)

GameSourceHub est livré **sans aucune source**. Chaque source est une **extension** : un petit
dossier de code Python que le serveur charge depuis `data/sources/`. Une extension lit un site,
un flux ou une API et rend des versions de jeux ; GameSourceHub fait le reste : regroupement par
jeu, identité IGDB/Steam, jaquettes, état des liens, catalogues publiés pour GameDeck et ROMDeck.

Une extension peut s’exporter dans un fichier `.gshsource` et s’importer sur une autre
installation. Le dossier [`docs/examples/example-json-feed`](examples/example-json-feed) est une
extension complète qui sert de modèle ; les tests du cœur l’installent et la font tourner.

## Sommaire

- [Structure d’une extension](#structure-d-une-extension)
- [Le manifeste](#le-manifeste)
- [La classe de source](#la-classe-de-source)
- [Ce que rend un scan](#ce-que-rend-un-scan)
- [Outils fournis par le cœur (SDK)](#outils-fournis-par-le-cœur-sdk)
- [Code partagé : les bibliothèques](#code-partagé-les-bibliothèques)
- [Sites à compte : se connecter une fois](#sites-à-compte-se-connecter-une-fois)
- [Résoudre ses liens au moment du clic](#résoudre-ses-liens-au-moment-du-clic)
- [Ajouter des routes d’API](#ajouter-des-routes-d-api)
- [Traduire ses textes](#traduire-ses-textes)
- [Tester une extension](#tester-une-extension)
- [Installer, exporter, importer, retirer](#installer-exporter-importer-retirer)
- [Renommer une source](#renommer-une-source)
- [Sécurité](#sécurité)
- [Règles à respecter](#règles-à-respecter)

## Structure d’une extension

```
mon-extension/
  manifest.json        identité, version, sources fournies, version du SDK
  plugin/__init__.py   SOURCES = [MaSource] ; HOOKS et ROUTERS facultatifs
  plugin/*.py          le reste du code (imports relatifs possibles : from .outils import …)
  i18n/en.json         facultatif : l’anglais des textes que la console affiche
  README.md            facultatif
  tests/, données…     facultatif, conservé tel quel
```

Le dossier porte l’`id` du manifeste. Le paquet `plugin/` est importé sous le nom
`gsh_sources.<python>`, où `<python>` vient du manifeste. Une extension fournit en principe
**une** source : elle s’exporte, s’importe, se renomme et se retire seule. Quand plusieurs sources
partagent leur code (une famille de sites), ce code va dans une **bibliothèque** que chacune
requiert (voir plus bas).

## Le manifeste

```json
{
  "format": "gamesourcehub-source-package",
  "formatVersion": 1,
  "id": "example-json-feed",
  "name": "Exemple : flux JSON",
  "version": "1.0.0",
  "description": "Source d’exemple : lit un fichier JSON public listant des jeux et leurs liens.",
  "author": "GameSourceHub",
  "license": "MIT",
  "python": "example_json_feed",
  "sources": ["example-json-feed"],
  "requires": {"sdk": 1, "gamesourcehub": ">=0.1.407"}
}
```

| Champ | Règle |
|---|---|
| `id` | minuscules, chiffres et tirets, 64 caractères au plus ; nom du dossier installé |
| `kind` | `source` (par défaut) ou `library` : une bibliothèque ne fournit aucune source, seulement du code |
| `version` | `majeur.mineur.correctif`, suffixe `-beta.1` ou `+build` permis |
| `python` | nom de module Python, unique parmi les extensions installées |
| `sources` | identifiants (`slug`) des sources de `SOURCES`, exactement les mêmes |
| `requires.sdk` | version du SDK attendue ; ce serveur fournit le SDK **1** |
| `requires.gamesourcehub` | facultatif, `>=X.Y.Z` |
| `requires.extensions` | facultatif : les extensions (bibliothèques) à charger avant celle-ci |
| `name`, `description`, `author`, `license`, `homepage` | texte affiché ; seul `name` est obligatoire |

Une extension refusée l’est avec un code stable (`invalid_manifest`, `incompatible_sdk`,
`core_too_old`, `source_conflict`, `python_conflict`…) et un message en clair.

## La classe de source

Une source dérive de `app.plugins.base.SourcePlugin` :

```python
from app.catalog import CatalogItem, DownloadURI
from app.plugins.base import FieldSpec, SourcePlugin


class MaSource(SourcePlugin):
    slug = 'ma-source'               # identifiant stable : réglages, planifications, exports
    name = 'Ma source'               # nom affiché, écrit dans chaque version
    description = 'Ce que la source lit.'
    domain = 'game'                  # 'game' : jeux PC (GameDeck) ; 'rom' : consoles (ROMDeck)
    authoritative_snapshot = True    # chaque scan rend le catalogue entier de la source
    fields = [FieldSpec('base_url', 'URL de base', default='https://exemple.org')]

    def scan(self, mode='incremental', options=None):
        self.check_cancelled()
        ...
        return [CatalogItem(...), ...]
```

Attributs utiles :

| Attribut | Effet |
|---|---|
| `fields` | réglages affichés dans la console : `FieldSpec(key, label, kind='text'|'password'|'number'|'bool'|'textarea'|'choices', secret=…, default=…, help=…, minimum=…, maximum=…, step=…)` |
| `authoritative_snapshot` | le scan rend tout le catalogue ; un scan « incrémental » est traité comme une actualisation complète |
| `incremental_requires_baseline` | un scan incrémental n’est permis qu’après un premier scan complet réussi |
| `full_snapshot_min_items` | un scan complet qui rend moins de versions est refusé (site en panne, page vide) |
| `incremental_label` | libellé du bouton de scan court |
| `exhaustive_full` | posé par le serveur pour « Scan complet » : lire jusqu’à la dernière page |
| `dedupe_collapse_guard` | refuse un scan dont le dédoublonnage supprime plus de 65 % des lignes |
| `resumable_full` | scan complet reprenable : le serveur peut publier ce qui est lu, voir `scan_metrics` |

Dans `scan` :

- `self.config` contient les réglages, valeurs par défaut comprises ;
- `self.log('…')` écrit dans le journal du job ;
- `self.diag('évènement', status=…, reason=…, **champs)` ajoute un diagnostic ;
- `self.check_cancelled()` arrête proprement si l’utilisateur annule le job ; l’appeler
  régulièrement, en particulier dans les boucles ;
- `mode` vaut `incremental` ou `full`.

Un réglage marqué `secret=True` n’apparaît jamais dans la console, les diagnostics ni les
exports de l’extension.

Un réglage `kind='choices'` est une liste à cocher que la source remplit elle-même : elle définit
`field_choices(key)`, qui rend des éléments `{"value", "label"}` (plus `detail` et `group`
facultatifs), lus depuis le site ou le service quand la personne ouvre la liste dans la console
(`POST /api/plugins/{slug}/choices/{key}`). La valeur enregistrée est la liste des valeurs cochées
(500 au plus).

Un scan est un gros travail : il attend son tour quand une reconstruction ou un autre scan complet
occupe déjà la mémoire. Une source qui ouvre le navigateur du serveur attend aussi une place libre ;
une place reste toujours réservée aux demandes des clients. Dans les deux cas, `check_cancelled()`
permet d’annuler pendant l’attente.

### Dire comment s’est passé un scan complet (`scan_metrics`)

En fin de scan, la source peut remplir `self.scan_metrics` (un dictionnaire) ; le serveur le lit
pour décider s’il publie un scan complet. Clés reconnues :

| Clé | Sens |
|---|---|
| `scan_exhaustive` | `True` si toutes les pages ont été lues, `False` sinon |
| `pages_scanned` | nombre de pages lues |
| `failed_pages` | pages restées en échec après les nouvelles tentatives réseau |
| `budget_exhausted` | le scan s’est arrêté sur son plafond de pages |

Pour une source console, un scan complet avec `scan_exhaustive=False` est refusé (le catalogue
précédent reste servi), sauf si le plafond n’a pas été atteint et que les pages en échec restent
peu nombreuses : 3 au plus, ou 0,2 % des pages lues. Ces pages sont relues au scan suivant. Une
source `resumable_full` peut aussi publier ce qu’elle a lu, si elle a enregistré un point de
reprise sans page en échec (`checkpoint_saved`, `continuation_required`, `checkpoint_generation`,
`queued_pages` ou `unexported_items`). Les autres clés apparaissent dans le journal du job.

## Ce que rend un scan

Une liste de `app.catalog.CatalogItem` pour les jeux PC, ou de `app.rom_catalog.RomCatalogItem`
pour les consoles. L’essentiel :

```python
CatalogItem(
    source=self.name, title='Mon jeu', page_url='https://exemple.org/mon-jeu',
    uris=[DownloadURI.from_url('https://exemple.org/mon-jeu.zip', label='Jeu complet',
                               size_bytes=1_400_000_000, package_type='full_game')],
    version='1.2', size_bytes=1_400_000_000, platforms=['windows'],
)
```

Ne publier que ce que la source dit vraiment : une taille, une version ou une plateforme inconnue
reste vide. Une page d’hébergeur (Gofile, Pixeldrain…) ou un conteneur (FileCrypt) n’est pas un
fichier : `DownloadURI.from_url` et les aides du SDK le marquent « à résoudre », et le client le
résout quand il en a besoin.

Depuis 0.1.416, `declared_payload_platforms=['windows']` (ou `'linux'`, `'macos'`) dit pour quel
système sont les fichiers de la sortie, quand la source le sait (une section Linux d’un forum, un
installeur Windows). C’est ce que GameDeck lit pour proposer la sortie ; `platforms` reste la liste
des plateformes du jeu.

Deux sorties de même titre et même version (une édition GOG et une portable, deux sujets d’un
forum) sont réunies par le dédoublonnage. Pour les garder distinctes, donnez à chacune un
`release_variant` propre (par exemple `'gog'`, `'portable'` ou l’identifiant du sujet) : il fait
partie de l’identité de la sortie.

## Outils fournis par le cœur (SDK)

| Module | Contenu |
|---|---|
| `app.plugins.base` | `SourcePlugin`, `FieldSpec` |
| `app.plugins.community_base` | `CommunitySource` : lecteur HTML borné (pages, budget, cookies de session, Chromium facultatif), `public_url`, `clean_page`, `challenged` |
| `app.plugins.community_cookies` | lecture des cookies de session collés dans un réglage |
| `app.plugins._detail_scan` | garde-fous des scans de fiches (`DetailScanGuard`) |
| `app.plugins.sdk` | `size_bytes`, `FILE_EXTS`, `file_suffix`, `rom_link`, `download_uri`, `title_id_kind`, `base_title_id`, `ClickResolver`, `save_settings`, `SDK_VERSION` |
| `app.plugins.phpbb` | connexion à un forum phpBB et conservation de sa session (voir plus bas) |
| `app.net` | `RequestPacer` (espacement des requêtes, adaptatif sur 429), `polite_request` |
| `app.catalog`, `app.rom_catalog` | `CatalogItem`, `DownloadURI`, `RomCatalogItem`, `rom_artifact`, `platform_alias` |
| `app.paths.state_root()` | dossier des données, pour un cache propre à la source (`data/<slug>/…`) |

Seules les bibliothèques déjà installées dans l’image du serveur sont disponibles (voir
`requirements.txt`) : une extension n’installe pas de dépendance.

**Site derrière Cloudflare.** `self.solve_cloudflare(url)` lit une page par le solveur Cloudflare
de l’installation, s’il y en a un (réglage de la source `cloudflare_solver_url`, réglage global de
la console, ou détection sur le réseau). Il rend `{"url", "status", "html", "cookies",
"user_agent"}`, ou `None` sans solveur : la source garde alors son chemin habituel. Les cookies et
l’agent servent aux pages suivantes du même site ; redemander quand une page revient avec un défi.
`CommunitySource` le fait déjà de lui-même. Réservé aux pages que la source lit : jamais un
fichier destiné à un client, la résolution d’un lien au clic ou le CAPTCHA d’une connexion.

## Code partagé : les bibliothèques

Une bibliothèque est une extension `"kind": "library"`, `"sources": []`, dont le
`plugin/__init__.py` ne déclare ni `SOURCES`, ni `HOOKS`, ni `ROUTERS`. Les sources qui l’utilisent
la déclarent et importent son code :

```json
"requires": {"sdk": 1, "extensions": ["lib-mes-sites"]}
```

```python
# plugin/__init__.py de l’extension « site-a »
from gsh_sources.lib_mes_sites.sites import SiteA
SOURCES = [SiteA]
```

Le serveur charge les bibliothèques avant les extensions qui les requièrent, refuse de retirer une
bibliothèque encore utilisée et recharge ses utilisatrices quand elle est remplacée. **Exporter une
source inclut ses bibliothèques** : le fichier s’installe seul sur une autre instance. À l’import,
une bibliothèque déjà installée avec les mêmes fichiers est laissée telle quelle ; dans une autre
version, elle n’est remplacée que si « remplacer » est coché.

## Sites à compte : se connecter une fois

Une source dont le site demande un compte peut proposer « Se connecter » dans ses réglages :

```python
class MaSource(SourcePlugin):
    account_login = True
    account_login_help = 'Ce que fait la connexion, en une phrase.'

    def login(self, username, password):
        ...  # se connecter au site
        return {'cookie_u': ..., 'cookie_k': ...}   # réglages secrets à enregistrer
```

`POST /api/plugins/{slug}/login` appelle `login()`, n’enregistre que les réglages **secrets**
déclarés que la méthode rend, jamais le mot de passe (ni dans la base, ni dans les journaux, ni
dans les exports), limite les essais à cinq par quart d’heure et refuse pendant un scan de la
source. Une connexion refusée lève `AccountLoginError(code, message)`.

Pour les forums **phpBB**, `app.plugins.phpbb` fait le travail : `login_with_requests` (formulaire
classique) ou `login_with_browser` (site qui vérifie JavaScript avant toute page),
`session_values` pour lire les cookies `u`, `k`, `sid` que le forum renvoie, `logged_in`. phpBB
**remplace la clé « Se souvenir de moi » à chaque nouvelle session** : la source doit enregistrer
la nouvelle clé dès qu’elle la reçoit, avec `app.plugins.sdk.save_settings(slug, {...})`, sinon
la session ne sert qu’une fois. `login_with_requests` refuse un formulaire qui demande un CAPTCHA
(`captcha_required`).

### Formulaire avec CAPTCHA (0.1.411)

Quand le formulaire du site demande toujours un CAPTCHA, la source déclare
`account_login = "captcha"` et deux méthodes :

```python
class MaSource(SourcePlugin):
    account_login = "captcha"
    account_login_help = 'Ce que fait la connexion, en une phrase.'

    def signin_spec(self):
        return phpbb.browser_signin_spec(self.config.get('topic_url'), PREFIXE)

    def signin_settings(self, cookies):
        v = phpbb.settings_from_cookies(cookies, PREFIXE, self.config.get('topic_url'))
        return {'cookie_u': v['u'], 'cookie_k': v['k'], 'cookie_sid': v['sid']}
```

« Se connecter » ouvre alors la page de connexion dans le navigateur du serveur, y tape le compte
saisi dans la console (pour cette connexion seulement), coche « Se souvenir de moi » et montre à la
personne **la seule case du CAPTCHA**, en image ; ses clics et ses glissés (pour une case qui demande de déplacer un élément) lui sont transmis. GameSourceHub ne
résout, ne devine et ne contourne rien. Une fois la case validée, le formulaire est envoyé et seuls
les réglages secrets rendus par `signin_settings` sont enregistrés. Une fenêtre à la fois sur le
serveur, trois minutes au plus, la page gardée sur l’hôte HTTPS du site.

Le même mode sert à un formulaire **sans** CAPTCHA, ou qui n’en demande qu’après des échecs :
s’il n’y a pas de case, le formulaire est envoyé tout de suite. Depuis 0.1.457, une page de
vérification affichée avant le formulaire (Cloudflare « Just a moment » qui ne passe pas seule)
est montrée de la même façon : la personne coche sa case, et le compte n’est tapé qu’une fois le
formulaire affiché par le site. Il reste en mémoire le temps de cette fenêtre seulement.

Routes : `POST /api/plugins/{slug}/login/start` (`username`, `password`), puis `…/login/frame`,
`…/login/input` (`frameId`, `action`, `x`, `y` relatifs à l’image), `…/login/send` et
`…/login/cancel`, avec `sessionId` et `lease` rendus par `start`. Une source qui n’est pas en mode
`captcha` répond 404 sur ces routes, et inversement pour `/login`.

## Résoudre ses liens au moment du clic

Quand GameDeck ou ROMDeck choisit un lien, `/api/download-resolver/resolve` le transforme en
téléchargement prêt. Les hébergeurs connus sont gérés par le cœur. Pour un lien propre au site,
l’extension déclare un `ClickResolver` dans `plugin/__init__.py` :

```python
from app.plugins.sdk import ClickResolver

def _matches(mode, url):
    return mode == 'ma-source' or url.startswith('https://exemple.org/download/')

def _resolve(payload, opened):
    from .resolution import resolve
    return resolve(payload, opened)

HOOKS = {'click_resolvers': [ClickResolver(id='ma-source', stage='early', matches=_matches, resolve=_resolve)]}
```

`stage='early'` passe avant tous les modes du cœur, `after_browser` après le mode générique
« browser ». Autre crochet : `source_file_page`, une fonction `url -> bool` qui reconnaît les
pages de fichier de la source pour les projections ROM.

## Ajouter des routes d’API

Une extension peut fournir des routes FastAPI (`ROUTERS = [router]`), montées au chargement et
retirées avec l’extension. Garder les chemins sous un préfixe propre à la source.

## Traduire ses textes

La console est en français ou en anglais (0.1.409). Elle traduit ses propres textes ; ceux
d’une extension (nom, description, libellés et aides des réglages, messages de `login()`)
viennent d’un fichier facultatif `i18n/en.json` à la racine de l’extension :

```json
{
  "strings": {
    "URL du flux JSON": "JSON feed URL",
    "Adresse HTTPS publique du fichier.": "Public HTTPS address of the file."
  },
  "patterns": [["(\\d+) jeu\\(x\\) retenu\\(s\\)", "$1 game(s) kept"]]
}
```

- `strings` : le texte français tel que la console l’affiche, puis l’anglais. Un nombre peut s’écrire
  `#` des deux côtés (`"# entrées": "# entries"`) ; le point final est facultatif.
- `patterns` : pour un texte qui contient une valeur, une expression régulière complète (ancrée) et
  son remplacement avec `$1`, `$2`… ; chaque partie capturée est elle-même traduite si possible.
- Le serveur les sert à la console par `GET /api/source-packages/translations?lang=en` ; le fichier
  voyage avec l’export de l’extension. Au-delà de 512 Kio, ou mal formé, il est ignoré.
- Ne pas traduire les données (titres, versions, noms de fichiers) : elles restent telles que la
  source les donne. La console ne lit aujourd’hui que l’anglais (`i18n/en.json`).

Les textes qu’écrit une source sont en français (la langue de la console) ; son anglais vient de ce
fichier. Une source peut aussi être écrite avec des textes anglais : ils s’affichent alors tels quels
dans les deux langues.

## Tester une extension

Une extension apporte ses propres tests. Le dossier d’extensions de développement
se déclare avec `GSH_SOURCES_DIR` (chemins séparés par `:`) : les extensions qui s’y trouvent sont
chargées en lecture seule, sans installation.

```sh
GSH_SOURCES_DIR=/chemin/vers/mes-extensions python -m pytest mes-extensions/tests
```

Un test ne doit pas dépendre du réseau : remplacer la session HTTP de la source par un objet de
test qui renvoie des pages enregistrées.

## Installer, exporter, importer, retirer

**Depuis la console**, page *Sources*, panneau *Extensions de sources* : exporter une extension,
une sélection (cases à cocher) ou toutes, importer un fichier `.gshsource` ou un export complet,
remplacer une version installée, retirer une extension, recharger. Les réglages de chaque source ont
aussi un lien *Exporter l’extension*. Un export inclut toujours les bibliothèques nécessaires.

**En ligne de commande**, sur le serveur (dans le conteneur, avec l’utilisateur du serveur) :

```sh
python -m app.source_packages list
python -m app.source_packages export ID [ID…] --out DOSSIER
python -m app.source_packages export-all --out DOSSIER
python -m app.source_packages import FICHIER [--replace] [--settings missing|all|none]
python -m app.source_packages remove ID
```

Après une installation en ligne de commande, *Recharger les extensions* (ou un redémarrage) charge
la nouvelle version.

**API** : `GET /api/source-packages`, `GET /api/source-packages/{id}/export`,
`GET /api/source-packages/export` (toutes, ou `?ids=a,b,c`), `POST /api/source-packages/import?replace=&settings=` (corps :
le fichier), `DELETE /api/source-packages/{id}`, `POST /api/source-packages/reload`,
`GET /api/source-packages/translations?lang=en`.

Le fichier exporté contient le code de l’extension et, dans `settings.json`, les réglages de ses
sources **sans les réglages secrets**. À l’import, ces réglages s’appliquent aux sources jamais
réglées sur l’installation (`missing`, par défaut), remplacent les réglages actuels (`all`) ou sont
ignorés (`none`). Retirer une extension supprime son code ; ses réglages, ses planifications et les
jeux déjà collectés restent, et la réinstaller les retrouve.

Le résultat d’un import dit, pour chaque extension : `installed`, `replaced`, `unchanged` (mêmes
fichiers déjà installés) ou `kept_installed` (bibliothèque déjà installée dans une autre version,
gardée faute de « remplacer »).

## Renommer une source

Dans les réglages d’une source, *Nom affiché* change son nom partout où il est montré : la console
(cartes, santé, planifications) et, depuis 0.1.411, GameDeck et ROMDeck. Les réponses des API
clientes, les catalogues téléchargés par `/download/…` et les catalogues publiés portent le nouveau
nom (`source`, `sources`, `origin_source`, `sourceIdentity.name`, `executionContext.sourcesByClient`, libellés et valeurs des facettes de source). Les
**identifiants ne changent pas** (`source_id`, identifiants de version, `sourceIdentity.id`) : un
jeu installé garde sa source et rien ne casse chez les clients. Un filtre envoyé avec le nouveau
nom trouve les mêmes jeux. Les ETag changent avec les noms, les clients rechargent donc leurs
copies ; un catalogue téléchargé par `/download` est alors envoyé en entier, sans plages d’octets. Sur le disque du serveur, les données gardent le nom d’origine, sur lequel reposent
certaines règles. Deux sources ne peuvent pas porter le même nom.

Le nom choisi part avec l’export de l’extension et revient à l’import. API :
`POST /api/plugins/{slug}/name` avec `{"name": "…"}` ; un nom vide rétablit celui d’origine.

## Sécurité

Une extension s’exécute avec les droits du serveur : installer une extension, c’est installer du
code. L’import et le retrait depuis la console demandent donc :

- le jeton d’installation `GSH_SOURCE_INSTALL_TOKEN`, défini dans le `.env` du serveur et saisi
  dans la console (en-tête `X-GSH-Install-Token`) ;
- ou une console protégée par `GSH_AUTH_TOKEN`.

Sans l’un ni l’autre, l’import se fait en ligne de commande sur le serveur. L’export ne contient
aucun secret. N’importer que des extensions dont on a lu le code.

## Règles à respecter

- Lire uniquement des pages publiques ou une session que l’utilisateur a lui-même fournie ; aucun
  contournement de CAPTCHA, de protection ou de restriction d’accès.
- Espacer les requêtes (`RequestPacer`) et respecter les 429 ; ne pas relire tout un site à chaque
  scan quand un scan court suffit.
- Ne jamais écrire de secret dans les journaux, les diagnostics ou les versions publiées.
- Ne publier que des liens ; GameSourceHub ne télécharge pas les jeux.
