# PC Discovery: the store without the full catalogue

[Français](DISCOVERY_STORE_API.md) · **English** · [Contents](README.en.md) · [API and integrations](CLIENT_API.en.md)

The Discovery API lets a client browse PC games, show a record and fetch a single version, without downloading the whole catalogue. This contract complements `gamesourcehub-storefront-v1` without changing its routes; `storeContractVersion: 1` announces the store features. A client must implement it to use it: GameSourceHub does not change the clients' code.

## Connecting and browsing without the full catalogue

Set up GameSourceHub's HTTPS origin or its `/api/discovery/bootstrap` URL. JSON paths starting with `/` are relative to this origin. The client must import neither `catalog.json` nor `catalog.index.json` to browse, show a record or fetch a single version.

1. `GET /api/discovery/bootstrap`: features, paths, separate rights, limits and state of the rankings.
2. `GET /api/discovery/home?section_limit=12`: card sections, local Top 50, available IGDB selections, categories and an optional featured item.
3. `GET /api/discovery/collections`: collection descriptors, availability, provenance and freshness.
4. `GET /api/discovery/collections/top_50?limit=24&offset=0`: one page of a collection.
5. `GET /api/discovery/games?q=hades&genre=Action&limit=24`: filtered local search. The existing parameters stay supported: source, platform, theme, mode, co-op, multiplayer, split screen, sort, offset, extras, similar_to, random seed, and `files_platform` (`linux`, `macos`, `windows`) to keep only the games with a version whose files are for that system.
6. `GET /api/discovery/games/pc%3Asteam%3A1145360`: a game's card, description and metadata.
7. `GET /api/discovery/games/pc%3Asteam%3A1145360/releases?limit=24`: versions of the chosen game only. Follow `nextOffset` until `null`.
8. After an explicit choice of version, `GET /api/store-downloads/releases/RELEASE_ID`: URIs, URI ids, options/groups/multipart and the requirements the client needs for this version.
9. If a URI needs resolving, use the existing `/api/download-resolver/resolve` contract. GameDeck stays responsible for choosing, the authorised resolution, downloading, checking, extracting and installing.

Responses trigger no game download. The server does not send the whole library and does not require the user to sign in to Steam.

## Collections and meaning

| ID | Meaning |
| --- | --- |
| `recommended` | Metadata quality of the local catalogue; heuristic |
| `top_50` | Up to 50 local games with a rating weighted by its number of votes; heuristic |
| `recently_added` | Latest additions to the GameSourceHub catalogue |
| `new_releases` | Release dates of the games already published, newest first |
| `coop` | Games marked co-op in the index |
| `split_screen` | Games whose metadata states split screen |
| `igdb_trending` | IGDB page visits, a trend proxy; no claim of universal popularity |
| `igdb_most_wanted` | Additions to IGDB "Want to Play" lists |
| `igdb_playing` | IGDB "Playing" lists; these are not concurrent players |
| `igdb_steam_most_played` | Steam 24 h peak players provided by IGDB |
| `igdb_steam_top_sellers` | Steam top-seller indicator provided by IGDB |
| `igdb_wishlisted_upcoming` | Most wishlisted upcoming games, a Steam indicator through IGDB |
| `igdb_twitch_watched` | Hours watched on Twitch over 24 h through IGDB |
| `igdb_top_rated` | IGDB query: released PC games, overall rating, at least 50 votes |
| `igdb_recent_hits` | IGDB query: PC releases of the last 90 days, at least 10 votes, sorted by rating |
| `igdb_upcoming` | IGDB query: PC release dates in the next 365 days |

External lists are filtered on PC and on main games/remakes/remasters/standalone expansions when the type is given. They return up to 50 games: no artificial filling if the sample does not hold 50 eligible games. Primitives look at the provider's first 100 rows; rating/date queries up to 200. Primitive positions are kept, including the gaps due to PC/availability filters. The lists do not claim to explore the whole of IGDB.

The local Top 50 uses `(rating × votes + 70 × 20) / (votes + 20)`. An unknown number of votes counts as zero; the result is a confidence ranking chosen by GameSourceHub, not a measure of popularity. Responses state `provider`, `metric`/`strategy` and `heuristic`.

`available_only=true` is the default of IGDB collections: it keeps the games resolved in the local index. Being there does not guarantee that a remote link works. `available_only=false` adds the informative IGDB games present in the cache, even without a GameSourceHub version. Those carry `availability.state: metadata_only`, zero versions and no `releasesPath`. GameDeck must show "no version available" and not offer an automatic install.

`availability.hasReleaseCandidates` states that declared candidates exist; `downloadReadinessChecked: false` recalls that no network check of these links took place while browsing. A version can also need the base game, an interactive resolution or runtime prerequisites.

## Recommendations and metadata

`GET /api/discovery/recommendations?seed_ids=pc:igdb:123,pc:steam:456&exclude_ids=pc:steam:789&limit=24` accepts up to eight seeds and a hundred exclusions, within the length limits of HTTP parameters. Alternative ids resolve to a single canonical identity; ambiguous matches are refused. The API leaves out the seeds and known exclusions, uses shared genres/themes/modes and gives `recommendationReason`.

Without a usable seed or a similar result, it offers a local-quality fallback that respects the exclusions, with `fallbackUsed`, `coldStart` and the explicit strategy. `personalized` stays false: the server does not know the player's private history. Recommendation responses are `private, no-store`.

The batches `/api/discovery/cards?ids=...` and `/api/discovery/metadata?ids=...` take up to 100 ids, keep the order and return the missing ones in `missing`. They also cover the informative IGDB records in the cache. The historical fields `title`, `display_title`, `requested_id` and `requested_game_id` stay present according to the existing contract.

New canonical publications keep screenshots, videos and languages in bounded amounts, only on `games[]`, not on each version line. Existing records get these additions at a future publication; this change starts no automatic scan/rebuild of the real catalogue. IGDB selections have their own enriched records in the cache. Local cards use the existing media paths; external records can give a direct IGDB image URL, without a client token.

## Freshness, cache and limits

Public Discover calls trigger no call to the IGDB API. A separate server refresh uses the existing IGDB credentials, with the shared rate limiter. It is on by default when IGDB is set up and checks its cache every five minutes after an initial 45-second delay. The fetch period is 24 h by default, adjustable from 6 to 168 h.

- `GET /api/discovery-admin/settings`: state and settings, reserved to administration.
- `POST /api/discovery-admin/settings`: `{ "enabled": true, "refreshHours": 24 }`.
- `POST /api/discovery-admin/rankings/refresh`: 202 response, started in the background; check the state afterwards.
- `GSH_DISCOVERY_RANKINGS_BACKGROUND=0` turns off only the automatic refresh.

Responses carry their dates and `stale`. A provider error keeps an old ranking for at most seven days, with its original age. An unavailable ranking stays explicitly empty; it is never silently replaced by a fake local ranking. The cache is written atomically and bounded to 12 MiB; provider responses are bounded to 6 MiB and requests have a limited network timeout. Only one refresh runs at a time.

`GET /api/discovery/revision` keeps `catalogRevision` and adds `storeRevision` and `rankingsUpdatedAt` to detect a new selection without reloading a full catalogue. Reads use ETags and the existing conditional responses.

The derived database of download versions is built as a stream from the server manifest, without loading it whole into RAM, then queried by `release_id`. It is private, limited to 512 MiB or to the catalogue's size when larger (see `GSH_STORE_DOWNLOADS_MAX_MB`), tied to the manifest's hash and invalidated when it changes. At most two requests of this family hold readers at once. A version that is ambiguous, partial beyond the limits or holds an unsupported address is refused.

## Permissions and compatibility

`GSH_PUBLIC_DISCOVERY` opens browsing reads only. **It opens neither downloads nor settings.** The client signs in as for the instance, or the owner separately turns on `GSH_PUBLIC_DOWNLOADS` for `/api/store-downloads/`. The resolver keeps its own `GSH_PUBLIC_RESOLVER` rule. Responses for downloadable versions are `private, no-store`; archive passwords already published only appear in this authorised response, never in public collections. No IGDB token, server cookie, arbitrary header or provider setting is exposed.

The proxy must let through the new browsing routes and the download/resolution routes that are really allowed. The historical alias `/api/media/discovery/` follows Discover's rights; download paths stay at the origin's root.

The Discovery snapshots and the download index are derived data: they rebuild from the catalogues when their format changes, without touching the sources' data.

Provider reference: [IGDB API — PopScore, popularity and limits](https://api-docs.igdb.com/#popscore). The API provides the data; the selection methods and contracts described here are GameSourceHub's.
