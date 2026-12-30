# Writing a source

[Français](SOURCES.md) · **English**

GameSourceHub ships **without any source**. Each source is an **extension**: a small folder of
Python code that the server loads from `data/sources/`. An extension reads a site, a feed or an
API and returns game versions; GameSourceHub does the rest: grouping per game, IGDB/Steam
identity, covers, link state, catalogues published for GameDeck and ROMDeck.

An extension can be exported to a `.gshsource` file and imported on another installation. The
folder [`docs/examples/example-json-feed`](examples/example-json-feed) is a complete extension that
serves as a model; the core's tests install it and run it.

## Contents

- [Structure of an extension](#structure-of-an-extension)
- [The manifest](#the-manifest)
- [The source class](#the-source-class)
- [What a scan returns](#what-a-scan-returns)
- [Tools provided by the core (SDK)](#tools-provided-by-the-core-sdk)
- [Shared code: libraries](#shared-code-libraries)
- [Sites with accounts: sign in once](#sites-with-accounts-sign-in-once)
- [Resolving its links at click time](#resolving-its-links-at-click-time)
- [Adding API routes](#adding-api-routes)
- [Translating its texts](#translating-its-texts)
- [Testing an extension](#testing-an-extension)
- [Install, export, import, remove](#install-export-import-remove)
- [Renaming a source](#renaming-a-source)
- [Security](#security)
- [Rules to follow](#rules-to-follow)

## Structure of an extension

```
my-extension/
  manifest.json        identity, version, sources provided, SDK version
  plugin/__init__.py   SOURCES = [MySource]; HOOKS and ROUTERS optional
  plugin/*.py          the rest of the code (relative imports allowed: from .tools import …)
  i18n/en.json         optional: English of the texts the console shows
  README.md            optional
  tests/, data…        optional, kept as they are
```

The folder carries the manifest's `id`. The `plugin/` package is imported under the name
`gsh_sources.<python>`, where `<python>` comes from the manifest. An extension normally provides
**one** source: it is exported, imported, renamed and removed on its own. When several sources
share their code (a family of sites), that code goes into a **library** that each one requires
(see below).

## The manifest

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

| Field | Rule |
|---|---|
| `id` | lower case, digits and hyphens, 64 characters at most; name of the installed folder |
| `kind` | `source` (default) or `library`: a library provides no source, only code |
| `version` | `major.minor.patch`, `-beta.1` or `+build` suffix allowed |
| `python` | Python module name, unique among installed extensions |
| `sources` | ids (`slug`) of the sources in `SOURCES`, exactly the same |
| `requires.sdk` | expected SDK version; this server provides SDK **1** |
| `requires.gamesourcehub` | optional, `>=X.Y.Z` |
| `requires.extensions` | optional: the extensions (libraries) to load before this one |
| `name`, `description`, `author`, `license`, `homepage` | displayed text; only `name` is required |

A refused extension is refused with a stable code (`invalid_manifest`, `incompatible_sdk`,
`core_too_old`, `source_conflict`, `python_conflict`…) and a plain message.

## The source class

A source derives from `app.plugins.base.SourcePlugin`:

```python
from app.catalog import CatalogItem, DownloadURI
from app.plugins.base import FieldSpec, SourcePlugin


class MySource(SourcePlugin):
    slug = 'my-source'               # stable id: settings, schedules, exports
    name = 'My source'               # displayed name, written into each version
    description = 'What the source reads.'
    domain = 'game'                  # 'game': PC games (GameDeck); 'rom': consoles (ROMDeck)
    authoritative_snapshot = True    # each scan returns the source's whole catalogue
    fields = [FieldSpec('base_url', 'Base URL', default='https://example.org')]

    def scan(self, mode='incremental', options=None):
        self.check_cancelled()
        ...
        return [CatalogItem(...), ...]
```

Useful attributes:

| Attribute | Effect |
|---|---|
| `fields` | settings shown in the console: `FieldSpec(key, label, kind='text'|'password'|'number'|'bool'|'textarea'|'choices', secret=…, default=…, help=…, minimum=…, maximum=…, step=…)` |
| `authoritative_snapshot` | the scan returns the whole catalogue; an "incremental" scan is treated as a full refresh |
| `incremental_requires_baseline` | an incremental scan is only allowed after a first successful full scan |
| `full_snapshot_min_items` | a full scan returning fewer versions is refused (site down, empty page) |
| `incremental_label` | label of the short scan button |
| `exhaustive_full` | set by the server for "Full scan": read up to the last page |
| `dedupe_collapse_guard` | refuses a scan whose deduplication removes more than 65 % of the rows |
| `resumable_full` | resumable full scan: the server can publish what was read, see `scan_metrics` |

In `scan`:

- `self.config` holds the settings, defaults included;
- `self.log('…')` writes into the job's log;
- `self.diag('event', status=…, reason=…, **fields)` adds a diagnostic;
- `self.check_cancelled()` stops cleanly if the user cancels the job; call it regularly,
  especially in loops;
- `mode` is `incremental` or `full`.

A setting marked `secret=True` never appears in the console, the diagnostics or the extension's
exports.

A `kind='choices'` setting is a tick list the source fills itself: it defines
`field_choices(key)`, which returns `{"value", "label"}` items (plus optional `detail` and
`group`), read from the site or service when the person opens the list in the console
(`POST /api/plugins/{slug}/choices/{key}`). The saved value is the list of ticked values (500 at
most).

A scan is heavy work: it waits for its turn when a rebuild or another full scan already uses the
memory. A source that opens the server's browser also waits for a free slot; one slot always stays
reserved for client requests. In both cases, `check_cancelled()` lets the job be cancelled while it
waits.

### Reporting how a full scan went (`scan_metrics`)

At the end of a scan, the source can fill `self.scan_metrics` (a dictionary); the server reads it
to decide whether a full scan is published. Recognised keys:

| Key | Meaning |
|---|---|
| `scan_exhaustive` | `True` when every page was read, `False` otherwise |
| `pages_scanned` | number of pages read |
| `failed_pages` | pages still failing after the network retries |
| `budget_exhausted` | the scan stopped on its page ceiling |

For a console source, a full scan with `scan_exhaustive=False` is refused (the previous catalogue
stays served), unless the ceiling was not reached and the failed pages stay few: 3 at most, or
0.2 % of the pages read. Those pages are read again by the next scan. A `resumable_full` source
can also publish what it read, when it saved a resume point with no failed page
(`checkpoint_saved`, `continuation_required`, `checkpoint_generation`, `queued_pages` or
`unexported_items`). Other keys show up in the job's log.

## What a scan returns

A list of `app.catalog.CatalogItem` for PC games, or of `app.rom_catalog.RomCatalogItem` for
consoles. The essentials:

```python
CatalogItem(
    source=self.name, title='My game', page_url='https://example.org/my-game',
    uris=[DownloadURI.from_url('https://example.org/my-game.zip', label='Full game',
                               size_bytes=1_400_000_000, package_type='full_game')],
    version='1.2', size_bytes=1_400_000_000, platforms=['windows'],
)
```

Only publish what the source really says: an unknown size, version or platform stays empty. A
host's page (Gofile, Pixeldrain…) or a container (FileCrypt) is not a file: `DownloadURI.from_url`
and the SDK helpers mark it "to resolve", and the client resolves it when it needs to.

Since 0.1.416, `declared_payload_platforms=['windows']` (or `'linux'`, `'macos'`) says which
system the release's files are for, when the source knows it (a Linux section of a forum, a
Windows installer). This is what GameDeck reads to offer the release; `platforms` remains the list
of the game's platforms.

Two releases with the same title and version (a GOG edition and a portable one, two topics of a
forum) are joined by deduplication. To keep them apart, give each one its own `release_variant`
(for example `'gog'`, `'portable'` or the topic id): it is part of the release's identity.

## Tools provided by the core (SDK)

| Module | Content |
|---|---|
| `app.plugins.base` | `SourcePlugin`, `FieldSpec` |
| `app.plugins.community_base` | `CommunitySource`: bounded HTML reader (pages, budget, session cookies, optional Chromium), `public_url`, `clean_page`, `challenged` |
| `app.plugins.community_cookies` | reading session cookies pasted into a setting |
| `app.plugins._detail_scan` | safeguards for page scans (`DetailScanGuard`) |
| `app.plugins.sdk` | `size_bytes`, `FILE_EXTS`, `file_suffix`, `rom_link`, `download_uri`, `title_id_kind`, `base_title_id`, `ClickResolver`, `save_settings`, `SDK_VERSION` |
| `app.plugins.phpbb` | signing in to a phpBB forum and keeping its session (see below) |
| `app.net` | `RequestPacer` (spacing of requests, adaptive on 429), `polite_request` |
| `app.catalog`, `app.rom_catalog` | `CatalogItem`, `DownloadURI`, `RomCatalogItem`, `rom_artifact`, `platform_alias` |
| `app.paths.state_root()` | data folder, for a cache specific to the source (`data/<slug>/…`) |

Only the libraries already installed in the server's image are available (see
`requirements.txt`): an extension does not install dependencies.

**Sites behind Cloudflare.** `self.solve_cloudflare(url)` reads a page through the installation's
Cloudflare solver, when there is one (the source's `cloudflare_solver_url` setting, the console's
global setting, or detection on the network). It returns `{"url", "status", "html", "cookies",
"user_agent"}`, or `None` without a solver: the source then keeps its usual path. The cookies and
user agent serve the next pages of the same site; ask again when a page comes back challenged.
`CommunitySource` already does this on its own. Only for pages the source reads: never a file
meant for a client, link resolution at click time or the CAPTCHA of a sign-in.

## Shared code: libraries

A library is an extension with `"kind": "library"`, `"sources": []`, whose `plugin/__init__.py`
declares neither `SOURCES`, nor `HOOKS`, nor `ROUTERS`. The sources that use it declare it and
import its code:

```json
"requires": {"sdk": 1, "extensions": ["lib-my-sites"]}
```

```python
# plugin/__init__.py of the "site-a" extension
from gsh_sources.lib_my_sites.sites import SiteA
SOURCES = [SiteA]
```

The server loads libraries before the extensions that require them, refuses to remove a library
still in use and reloads its users when it is replaced. **Exporting a source includes its
libraries**: the file installs on its own on another instance. On import, a library already
installed with the same files is left as it is; in another version, it is only replaced if
"replace" is ticked.

## Sites with accounts: sign in once

A source whose site needs an account can offer "Sign in" in its settings:

```python
class MySource(SourcePlugin):
    account_login = True
    account_login_help = 'What signing in does, in one sentence.'

    def login(self, username, password):
        ...  # sign in to the site
        return {'cookie_u': ..., 'cookie_k': ...}   # secret settings to save
```

`POST /api/plugins/{slug}/login` calls `login()`, saves only the declared **secret** settings the
method returns, never the password (not in the database, the logs or the exports), limits attempts
to five per quarter of an hour and refuses during a scan of the source. A refused sign-in raises
`AccountLoginError(code, message)`.

For **phpBB** forums, `app.plugins.phpbb` does the work: `login_with_requests` (classic form) or
`login_with_browser` (site that checks JavaScript before any page), `session_values` to read the
`u`, `k`, `sid` cookies the forum returns, `logged_in`. phpBB **replaces the "Remember me" key at
each new session**: the source must save the new key as soon as it gets it, with
`app.plugins.sdk.save_settings(slug, {...})`, otherwise the session only works once.
`login_with_requests` refuses a form that asks for a CAPTCHA (`captcha_required`).

### Form with a CAPTCHA (0.1.411)

When the site's form always asks for a CAPTCHA, the source declares `account_login = "captcha"`
and two methods:

```python
class MySource(SourcePlugin):
    account_login = "captcha"
    account_login_help = 'What signing in does, in one sentence.'

    def signin_spec(self):
        return phpbb.browser_signin_spec(self.config.get('topic_url'), PREFIX)

    def signin_settings(self, cookies):
        v = phpbb.settings_from_cookies(cookies, PREFIX, self.config.get('topic_url'))
        return {'cookie_u': v['u'], 'cookie_k': v['k'], 'cookie_sid': v['sid']}
```

"Sign in" then opens the sign-in page in the server's browser, types in the account entered in the
console (for this sign-in only), ticks "Remember me" and shows the person **only the CAPTCHA box**,
as an image; their clicks and drags (for a box that asks to move a piece) are passed to it. GameSourceHub solves, guesses and bypasses nothing.
Once the box is answered, the form is sent and only the secret settings returned by
`signin_settings` are saved. One window at a time on the server, three minutes at most, the page
kept on the site's HTTPS host.

The same mode serves a form **without** a CAPTCHA, or one that only asks for it after failures:
when there is no box, the form is sent at once. Since 0.1.457, a check page shown before the form
(a Cloudflare "Just a moment" that does not clear by itself) is shown the same way: the person
ticks its box, and the account is typed only once the site shows the form. It stays in memory for
the time of that window only.

Routes: `POST /api/plugins/{slug}/login/start` (`username`, `password`), then `…/login/frame`,
`…/login/input` (`frameId`, `action`, `x`, `y` relative to the image), `…/login/send` and
`…/login/cancel`, with the `sessionId` and `lease` returned by `start`. A source not in `captcha`
mode answers 404 on these routes, and the other way round for `/login`.

## Resolving its links at click time

When GameDeck or ROMDeck picks a link, `/api/download-resolver/resolve` turns it into a ready
download. Known hosts are handled by the core. For a link specific to the site, the extension
declares a `ClickResolver` in `plugin/__init__.py`:

```python
from app.plugins.sdk import ClickResolver

def _matches(mode, url):
    return mode == 'my-source' or url.startswith('https://example.org/download/')

def _resolve(payload, opened):
    from .resolution import resolve
    return resolve(payload, opened)

HOOKS = {'click_resolvers': [ClickResolver(id='my-source', stage='early', matches=_matches, resolve=_resolve)]}
```

`stage='early'` runs before every core mode, `after_browser` after the generic "browser" mode.
Another hook: `source_file_page`, a `url -> bool` function that recognises the source's file pages
for the ROM projections.

## Adding API routes

An extension can provide FastAPI routes (`ROUTERS = [router]`), mounted at load time and removed
with the extension. Keep the paths under a prefix specific to the source.

## Translating its texts

The console is in French or English (0.1.409). It translates its own texts; those of an extension
(name, description, setting labels and help, `login()` messages) come from an optional
`i18n/en.json` file at the root of the extension:

```json
{
  "strings": {
    "URL du flux JSON": "JSON feed URL",
    "Adresse HTTPS publique du fichier.": "Public HTTPS address of the file."
  },
  "patterns": [["(\\d+) jeu\\(x\\) retenu\\(s\\)", "$1 game(s) kept"]]
}
```

- `strings`: the French text as the console shows it, then the English. A number can be written
  `#` on both sides (`"# entrées": "# entries"`); the final period is optional.
- `patterns`: for a text that holds a value, a full (anchored) regular expression and its
  replacement with `$1`, `$2`…; each captured part is translated in turn when possible.
- The server serves them to the console through `GET /api/source-packages/translations?lang=en`;
  the file travels with the extension's export. Beyond 512 KiB, or malformed, it is ignored.
- Do not translate data (titles, versions, file names): they stay as the source gives them. The
  console only reads English today (`i18n/en.json`).

The texts a source writes are in French (the console's language); its English comes from this
file. A source can also be written with English texts: they then show unchanged in both languages.

## Testing an extension

An extension brings its own tests. The development extensions folder is declared with
`GSH_SOURCES_DIR` (paths separated by `:`): the extensions found there are loaded read-only,
without installation.

```sh
GSH_SOURCES_DIR=/path/to/my-extensions python -m pytest my-extensions/tests
```

A test should not depend on the network: replace the source's HTTP session with a test object
that returns recorded pages.

## Install, export, import, remove

**From the console**, *Sources* page, *Source extensions* panel: export one extension, a selection
(checkboxes) or all of them, import a `.gshsource` file or a full export, replace an installed
version, remove an extension, reload. Each source's settings also have an *Export the extension*
link. An export always includes the libraries needed.

**On the command line**, on the server (in the container, as the server's user):

```sh
python -m app.source_packages list
python -m app.source_packages export ID [ID…] --out FOLDER
python -m app.source_packages export-all --out FOLDER
python -m app.source_packages import FILE [--replace] [--settings missing|all|none]
python -m app.source_packages remove ID
```

After an install on the command line, *Reload extensions* (or a restart) loads the new version.

**API**: `GET /api/source-packages`, `GET /api/source-packages/{id}/export`,
`GET /api/source-packages/export` (all, or `?ids=a,b,c`), `POST /api/source-packages/import?replace=&settings=` (body:
the file), `DELETE /api/source-packages/{id}`, `POST /api/source-packages/reload`,
`GET /api/source-packages/translations?lang=en`.

The exported file holds the extension's code and, in `settings.json`, the settings of its sources
**without the secret settings**. On import, these settings apply to sources never set up on the
installation (`missing`, the default), replace the current settings (`all`) or are ignored
(`none`). Removing an extension deletes its code; its settings, its schedules and the games already
collected stay, and reinstalling it finds them again.

An import's result states, for each extension: `installed`, `replaced`, `unchanged` (same files
already installed) or `kept_installed` (library already installed in another version, kept since
"replace" was not ticked).

## Renaming a source

In a source's settings, *Display name* changes its name wherever it is shown: the console (cards,
health, schedules) and, since 0.1.411, GameDeck and ROMDeck. The client API answers, the catalogues
downloaded through `/download/…` and the published catalogues carry the new name (`source`,
`sources`, `origin_source`, `sourceIdentity.name`, `executionContext.sourcesByClient`, labels and values of the source facets). The **ids do not change**
(`source_id`, release ids, `sourceIdentity.id`): an installed game keeps its source and nothing
breaks in the clients. A filter sent with the new name finds the same games. ETags change with the
names, so the clients reload their copies; a catalogue downloaded through `/download` is then sent whole, without byte ranges. On the server's disk, the data keeps the original name,
which some rules rely on. Two sources cannot share a name.

The chosen name leaves with the extension's export and comes back on import. API:
`POST /api/plugins/{slug}/name` with `{"name": "…"}`; an empty name restores the original one.

## Security

An extension runs with the server's rights: installing an extension means installing code.
Importing and removing from the console therefore need:

- the install token `GSH_SOURCE_INSTALL_TOKEN`, set in the server's `.env` and typed into the
  console (header `X-GSH-Install-Token`);
- or a console protected by `GSH_AUTH_TOKEN`.

Without either, importing is done on the command line on the server. The export holds no secret.
Only import extensions whose code you have read.

## Rules to follow

- Read only public pages or a session the user provided themselves; no bypassing of CAPTCHAs,
  protections or access restrictions.
- Space requests (`RequestPacer`) and respect 429s; do not read a whole site again at each scan
  when a short scan is enough.
- Never write a secret into logs, diagnostics or published versions.
- Publish only links; GameSourceHub does not download games.
