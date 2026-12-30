# Creating your own catalogue source for GameDeck, without GameSourceHub

[Français](CUSTOM_CATALOG_SOURCE.md) · **English** · [Contents](README.en.md) · [API and integrations](CLIENT_API.en.md)

> This page follows the format reference kept in the GameDeck repository
> (`docs/CATALOG_SOURCE_FORMAT.md`). GameDeck is the reader of this format: if they differ, its
> page and its validator are authoritative. GameSourceHub produces the same format
> (`gamesourcehub-manifest-v1`) and adds services a plain file cannot offer, listed below; the
> [differences with its export](#differences-with-gamesourcehub-s-export) are listed at the end of the page.
>
> The validator `scripts/validate_source_manifest.py`, the examples `docs/examples/source-*.json` and
> the linked pages (`CREATE_SOURCE.md`, `SOURCE_SERVICE_ENTRYPOINTS.md`) are in the
> [GameDeck repository](https://github.com/GaetRekt/GameDeck).

This page describes, field by field, the JSON file a third-party tool must produce so that
GameDeck shows and installs its games **as if they came from GameSourceHub**, without running
that service. It is taken from the code that reads these files (`gamedeck/providers/gamesourcehub_row.py`,
`gamesourcehub_rich.py`, `gamesourcehub_transport.py`): a field missing from here is not read.

[Step-by-step guide and examples](https://github.com/GaetRekt/GameDeck/blob/main/docs/CREATE_SOURCE.md) · [Complete example](https://github.com/GaetRekt/GameDeck/blob/main/docs/examples/source-complete.json) ·
[Multipart](https://github.com/GaetRekt/GameDeck/blob/main/docs/examples/source-multipart.json) · [Real SuperTux case](https://github.com/GaetRekt/GameDeck/blob/main/docs/examples/source-supertux-official.json)

## In one minute

1. Produce **one UTF-8 JSON file** of the form below, one `items` entry per downloadable
   release.
2. Publish it over **HTTPS** (raw file, not an HTML page).
3. Check it: `python3 scripts/validate_source_manifest.py my-catalogue.json`.
4. Add it in **GameDeck → Sources**, test, then sync the catalogue.

Never write into GameDeck's internal files (`catalog.json`, `library.json`, SQLite indexes):
they are rebuilt from the sources at every sync.

```json
{
  "schema": "gamesourcehub-manifest-v1",
  "generatedAt": "2026-11-15T12:00:00Z",
  "source": "my-pc-catalogue",
  "sourceName": "My PC catalogue",
  "items": [
    {
      "id": "my-game-linux-1.2.0",
      "title": "My Game",
      "version": "1.2.0",
      "platforms": ["linux"],
      "description": "Presentation text.",
      "genres": ["Platformer"],
      "size_bytes": 299903480,
      "release_date": "2026-03-15T06:04:25Z",
      "artwork": {
        "cover": "https://example.org/my-game/cover-600x900.jpg",
        "hero": "https://example.org/my-game/hero-1920x620.jpg",
        "header": "https://example.org/my-game/header-460x215.jpg"
      },
      "uris": [
        {
          "url": "https://example.org/my-game/MyGame-1.2.0.AppImage",
          "kind": "direct",
          "filename": "MyGame-1.2.0.AppImage",
          "size_bytes": 299903480,
          "checksum": "sha256:8f6f083d073600b56e20dfe7d880da3199a6dfaa318669ef1a2e132927f2d761"
        }
      ]
    }
  ]
}
```

## Envelope

| Field | Type | Required | Role |
|---|---|---|---|
| `schema` | text | yes | Exactly `gamesourcehub-manifest-v1`. The name refers to the format, not the software. |
| `items` | list | yes | The releases. An empty list is valid. |
| `source` | text | advised | Stable id of the origin, reused by entries that give none. |
| `sourceName` | text | advised | Readable name of the origin. |
| `generatedAt` | ISO 8601 date | advised | Date the file was generated. |
| `discoveryService` | object | no | Only if a real compatible server exists, see below. |

## One `items` entry = one release

### Identity

| Field | Type | Role |
|---|---|---|
| `id` | text | **Required and stable.** Identifies this release from one sync to the next; changing it loses the link with a game already installed. |
| `title` | text | **Required.** Name of the game, without version or repack name. |
| `version` | text | Version of the release. Used to offer updates. |
| `source` | text | Origin of this release, if it differs from the envelope's. Keep it the same from one version to the next so the update stays on the same origin. |
| `platforms` | list of texts | `windows`, `linux`… The file's real platforms. |
| `steam_appid` | integer | Id of the **Steam page of the real game**, only when certain. Turns on the cover, news, friends and the "Installed" badge in Discover. Never guess it. |
| `canonical_game_id` | text | Id shared by all the releases of the same game (for example `pc:igdb:154633`). Without it, grouping is done on the title. |
| `canonical_title`, `display_title` | text | Reference title and display title, if the release's `title` is less clean. |
| `external_ids` | object | External ids as text, for example `{"igdb_id": "154633"}`. |
| `page_url` | URL | Public page of the release. |

Several entries for the same game (same `canonical_game_id`, otherwise same title) form **a
single page** in the catalogue, with the choice of release at install time.

### Presentation

| Field | Type | Role |
|---|---|---|
| `description` | text | Presentation (16,000 characters at most). |
| `genres`, `developers`, `publishers` | lists of texts | Shown on the page; `genres` feeds the Genre filter. |
| `release_date`, `published_at`, `updated_at` | ISO 8601 dates | Game release, publication and last change of the release. |
| `size_bytes` | integer | Size to download. `size_text` can give a label. |
| `artwork` | object | HTTPS images, see the next table. |
| `screenshots` | list of HTTPS URLs | Screenshots for the Media tab (24 at most). |
| `languages` | list of texts | Languages of the release. |
| `multiplayer`, `coop` | booleans | Only fill in when known; missing means "unknown", not "no". |
| `game_modes`, `themes`, `franchises`, `collections`, `player_perspectives`, `alternative_names` | lists of texts | Page details and search help (`alternative_names`). |
| `language_supports` | list of objects | `{"language": "Français", "locale": "fr-FR", "support_type": "Interface"}`; one line per language/type pair. |
| `websites` | list of objects | `{"url": "https://…", "type": "official"}`. |
| `videos` | list of objects | `{"video_id": "…", "name": "Trailer"}`. |
| `multiplayer_details` | object | Booleans `campaigncoop`, `dropin`, `lancoop`, `offlinecoop`, `onlinecoop`, `splitscreen`, `splitscreenonline`; integers `offlinecoopmax`, `offlinemax`, `onlinecoopmax`, `onlinemax`. |
| `rating`, `aggregated_rating`, `total_rating` and their `_count` | numbers | Ratings out of 100. |

These fields can also be placed in an `extra` object of the entry; the entry's value wins.

### Images

| `artwork.` | Advised format | Where it is used |
|---|---|---|
| `cover` | **Portrait**, 600×900 | Catalogue and library tiles. |
| `hero` | Wide landscape, 1920×620 | Page banner. |
| `header` | Landscape, 460×215 | Page capsule and fallback. |
| `logo` | Transparent PNG | Logo of the Steam page. |
| `icon` | Square | Notifications and shortcut. |

Direct HTTPS URLs to JPEG or PNG images. **Give a real portrait `cover`**: if `cover`
is a landscape image (a title logo, a screenshot), the tile shows it whole on a `hero` or
`header` background, which stays readable but is not a cover. Without any image, the tile
shows the title.

### Files to download: `uris`

`uris` is a list. Each element is a URL as text or, preferably, an object:

| Field | Type | Role |
|---|---|---|
| `url` | text | **Required.** `https://…` (final file), `https://….torrent` or `magnet:?…`. |
| `kind` | text | `direct`, `torrent`. Indicative: the transport is deduced from the URL. |
| `filename` | text | Real file name, essential for a multipart (`game.7z.001`, `game.7z.002`…). |
| `size_bytes` | integer | Size of this file. |
| `checksum` | text | `sha256:<64 hex>` (or `sha512:`). Checked after download. |
| `label` | text | Label of the method in the install choice. |
| `host` | text | Name of the host, shown. |

Rules:

- A direct URL must return **the file itself**. A waiting, advertising or CAPTCHA page cannot be
  installed from a plain JSON file.
- Several methods for **the same content** (a direct link and a torrent) can coexist.
- A multipart lists **all** its parts, in order, with their real names.
- Do not present two different files as two mirrors.
- An entry without an installable `uris` is shown but cannot be installed.

## What GameDeck does with the file

| Feature | With this file alone | Also needs a server |
|---|---|---|
| Catalogue, search, Source/Genre filters | yes | — |
| Page: description, images, screenshots, dates, languages | yes | — |
| Choice of release, direct or torrent download, check, install | yes | — |
| Updates of an installed game (new entry of the same game, newer `version`, same `source`) | yes | — |
| Steam shortcut, Steam covers, news, friends | yes if `steam_appid` is exact | — |
| Discover home | local home, drawn from the catalogue | editorial collections, recommendations, facets |
| Links to resolve (hosts with a wait, CAPTCHA, containers) | no | resolution service |
| Extended catalogue of community launchers | local profiles only | launcher registry |

The services in the right-hand column are announced by `discoveryService.baseUrl`, which must
point to an HTTPS server that **really follows** the contracts GameDeck uses
(`capabilities`, `home`, `games`, `facets`, `metadata`, resolution, launchers). Describing them in
the JSON without a server does not create the feature: see [service entry points](https://github.com/GaetRekt/GameDeck/blob/main/docs/SOURCE_SERVICE_ENTRYPOINTS.md).


## Security and limits

- The source provides data and files. No field is run: no command, script or launch option.
- Only `https://` URLs (and `magnet:` for a torrent) can be installed; an image or a screenshot that is not `https://` is ignored.
- Texts are bounded (titles 512, descriptions 16,000, URLs 8,192 characters) and lists are cut;
  a field of an unexpected type is ignored, not converted.
- A file of several tens of MB is accepted, but every sync reads it again in full: prefer one
  entry per release really offered.

## Checking your file

```bash
python3 scripts/validate_source_manifest.py my-catalogue.json          # readable summary
python3 scripts/validate_source_manifest.py --json my-catalogue.json   # for a tool
```

The validator makes no network request. It reports as an **error** what prevents reading or
installing (schema, missing `id` or `title`, duplicate `id`, non-HTTPS URL) and as a **warning**
what degrades the result (no declared portrait cover, no size, no hash, release without a file).
Exit code 1 if there is an error.

## Differences with GameSourceHub's export

The reference above describes what a third party must write. GameSourceHub's export
(`exports/unified/catalog.json`) follows the same schema, with a few differences worth knowing.

**Identifier of an entry.** The reference and the validator require `id`. GameSourceHub writes
`release_id`, never `id`. GameDeck's reader, however, builds a release's identifier from
`release_id`, otherwise from the first `uri_ids`, otherwise from a fingerprint that includes the
**position of the entry** in `items`: it does not read `id`. A third-party catalogue that only gives
`id` therefore loses the link with installed games as soon as an entry is removed or moved. Until
GameDeck reads `id`, write **both** fields, with the same stable value.

**Written by the reference, absent from GameSourceHub's export:**

| Field | Explanation |
|---|---|
| `id` | See above: GameSourceHub writes `release_id`. |
| `sourceName` (envelope of the unified catalogue) | Each source's name is given by `sourceStats` and by the `source` field of each entry. |
| `discoveryService` (envelope) | Services are announced by `catalogSet`, `runtimeResolver`, `downloadResolver` and `mediaService`. |
| `artwork.logo`, `artwork.icon` | Absent from the PC catalogue rather than made up. Console records can carry a logo, served by the API only. |
| `rating_count`, `aggregated_rating_count`, `total_rating_count` | Written only when the source or IGDB provides them. |

**Written by GameSourceHub, absent from the reference.** The reference describes the minimum useful
to a third party; GameSourceHub adds provider-specific fields that a third party can leave out:
identity and provenance (`release_id`, `source_id`, `match_method`, `confidence`, `igdb_id`…),
nature of the content (`content_kind`, `requires_base_game`, `release_variant`…), download and
launch (`uri_ids`, `download_options`, `launch_requirements`, `hypervisor_*` fields…) and, in each
`uris[]`, the state and resolution of the link (`link_access`, `download_readiness`,
`resolver_type`…). Their meaning is described in [API and integrations](CLIENT_API.en.md) and in
the client contract log.

To redo this survey without changing anything: read the entries of `exports/unified/catalog.json`
line by line (one entry per line, two spaces of indentation for the envelope, four for `items`),
gather the keys seen and compare them with the names in the first column of the tables above.
