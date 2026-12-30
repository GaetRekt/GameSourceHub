# Exported catalogue contract

[Français](CATALOG_CLIENT_CONTRACT.md) · **English** · [Contents](README.en.md) · [API and integrations](CLIENT_API.en.md)

GameSourceHub publishes a full catalogue of PC games, in the `gamesourcehub-manifest-v1` format.
Clients can download it (`/download/exports/unified/catalog.json`) or receive it through a
publication; those that only want to browse the store and fetch one version should use the
[Discovery API](DISCOVERY_STORE_API.en.md) instead, which avoids this full transfer. This page
describes where the files are, how to read their fields and what the client projection removes.

## Files

| File | Content |
| --- | --- |
| `exports/unified/catalog.json` | Client catalogue: one entry per version (`items`), with the envelope (`catalogSet`, `runtimeResolver`, `downloadResolver`, `mediaService`, `sourceStats`…). |
| `exports/unified/catalog.index.json` | Compact index (`gamesourcehub-index-v1`): one row per game and its versions, without download addresses. |
| `data/unified/catalog.json` | Durable copy of the catalogue, not filtered by link state; used for rebuilds and to repair the public exports. |
| `exports/manifest/`, `exports/hydra/`, `exports/hydra-enriched/` | Per-source exports. |

Each source's manifests stay complete: collection diagnostics, provenance and recovery fields are
kept there. The client catalogue is a lighter projection of them.

The file is written one entry per line, with two spaces of indentation for the envelope and four for
the `items` entries, so it can be read as a stream without loading it whole.

## Reading the fields

- A missing field, `null`, an empty string, an empty list or object mean "unknown".
- `false` and `0` are explicit answers: they can contradict what the title suggests.
- Exception: `payload_platforms: []` is kept empty on purpose. It means "the source does not say
  which system these files are for", which differs from a field missing in an older catalogue.
- A field the client does not know must be ignored, not rejected: new fields are added over versions
  without changing the schema.

## What an entry holds

| Family | Use on the client's side |
| --- | --- |
| Canonical identity, version, Steam and IGDB ids, confidence, ambiguity | Group the versions of one game, choose a version, search, refuse doubtful matches |
| URIs and their ids, options, groups, parts, hashes, readiness, resolver | Choose and download; transport descriptors are never changed by the projection |
| Archive password, sizes, languages, DLC, bonuses, required base game | Extract, install and choose the right version |
| Platforms of the files (`payload_platforms`), recommended client (`recommended_client`) | Offer the version to the right client and for the right system |
| Declared online play (`online_play_declared`, `online_fix_available`) | Tell the game's modes apart from what this copy allows |
| Hypervisor and launch requirements | Compatibility and information before install |
| Description, images, screenshots, videos, websites, ratings and votes | Records, rankings and browsing |
| Game modes, multiplayer details, languages, genres, themes, franchises, release date | Filters, recommendations and record details |
| Source and collection dates | Sorting, freshness and displayed provenance |
| Non-empty unknown extensions | Compatibility with future features |

A source's name can be changed in the console: the catalogue then carries the new name in `source`,
but the ids (`source_id`, `release_id`, `canonical_game_id`) do not change.

The envelope also announces, in `catalogSet.providerCertification`, that the games come from a
provider designated by the instance's owner. This certification checks neither the files nor their
compatibility: those states stay described by each version's technical fields.

## What the client projection removes

- Empty optional root fields (`null`, empty strings, lists and objects), except `payload_platforms`.
  Booleans and numbers are never removed.
- In `extra`, copies strictly equal to a root field, type included. Contradictory values are kept.
- Identity copies equal to the canonical root fields; extensions and differences stay in
  `extra.identity`.
- The server diagnostics listed in `app/services/catalog_publication.py` (`SERVER_EXTRA`):
  enrichment providers, intermediate names, deduction evidence, old feed ids, markers of past
  repairs. The list is closed: nothing is removed by prefix.

Useful fields such as `protondb`, Steam builds, save paths, hashes, access instructions or install
options are not removed.

## Excluded links

A link GameSourceHub knows to be dead (checked by itself, or removed from the source's page) does not
appear in the public exports; it stays in the manifests and in the durable copy. Since 0.1.445, a
change in a link's state re-filters the public exports from that copy within minutes, without
rebuilding the catalogue. Details are in the client contract log.

## Limits

A game's rich metadata is repeated in each of its versions, to keep the schema existing clients read.
The catalogue can therefore weigh several hundred MB; this is why the Discovery API and the
per-version download unit exist.

A change in the projection does not rewrite existing data: it applies at the next catalogue rebuild.
