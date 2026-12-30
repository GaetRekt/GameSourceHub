# Environment variables

[Français](ENVIRONMENT.md) · **English** · [Contents](README.en.md) · [Installation](INSTALLATION.en.md)

Every variable the server reads, with its default value. With Docker, they go into the `.env` file
next to `docker-compose.yml`; the provided Compose passes the most common ones to the container, and
others are added to its `environment` section. A boolean is "true" for `1`, `true`, `yes` or `on`,
and "false" for `0`, `false`, `no` or `off`.

Most instances only need `GSH_AUTH_TOKEN`, the public addresses when clients go through a reverse
proxy, and IGDB credentials. The other variables fit the server to a small machine or help diagnose
a problem.

## Access and security

| Variable | Default | Role |
|---|---|---|
| `GSH_AUTH_TOKEN` | *(empty)* | Protects the interface and the API (Bearer or Basic), except `/healthz`. In a browser: any user name, this token as the password. **Essential** as soon as other machines can reach the port. |
| `GSH_AUTH_USER` | *(empty)* | Requires a given user name for Basic authentication. Empty: any name is accepted. |
| `GSH_CSRF_PROTECTION` | `1` | Refuses write requests sent by a browser from another origin. |
| `GSH_TRUSTED_ORIGINS` | *(empty)* | Extra accepted origins (comma-separated), for example the public address behind a reverse proxy that rewrites the `Host` header. |
| `GSH_PUBLIC_DISCOVERY` | `0` | Opens Discovery browsing reads (PC and consoles) without the token. Opens neither downloads nor settings. |
| `GSH_PUBLIC_MEDIA` | `0` | Opens image reads (`GET` and `HEAD` on `/api/media/*`) without the token. |
| `GSH_PUBLIC_DOWNLOADS` | `0` | Opens download units (`/api/store-downloads/`, `/api/rom-store-downloads/`) and `/download/exports/…` files without the token. |
| `GSH_PUBLIC_RESOLVER` | `0` | Opens `/api/download-resolver/*` without the token. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Addresses of the reverse proxies allowed to set `X-Forwarded-For`. Never use `*` if the port can be reached without going through the proxy. |

Each public opening has its own scope: opening one gives access neither to administration nor to the
others.

## Addresses announced to clients

| Variable | Default | Role |
|---|---|---|
| `GSH_DISCOVERY_PUBLIC_URL` | *(empty)* | HTTPS origin of GameSourceHub written into the catalogues, so clients find the Discovery API. |
| `GSH_RESOLVER_PUBLIC_URL` | *(empty)* | HTTPS address of the link resolver announced in the catalogues. Overrides the Publication page setting. |
| `GSH_MEDIA_PUBLIC_URL` | *(empty)* | Address of the image API announced in the catalogues; turns the image service on. |

## Source extensions

| Variable | Default | Role |
|---|---|---|
| `GSH_SOURCE_INSTALL_TOKEN` | *(empty)* | Token required to import or remove an extension from the console (header `X-GSH-Install-Token`). Empty: command-line import only, unless the console is protected by `GSH_AUTH_TOKEN`. To be written into `.env` from the server's terminal. |
| `GSH_CLOUDFLARE_SOLVER_URL` | *(empty)* | Address of a FlareSolverr or Byparr service for scan pages blocked by Cloudflare (for example `http://byparr:8191`). Empty: the console setting, otherwise `gsh-byparr`, `byparr` or `flaresolverr` found on the network; `off`: never. |
| `GSH_SOURCES_DIR` | *(empty)* | Extension folders loaded read-only, separated by `:` (development and tests). An extension installed in `data/sources/` wins. |

## Data and container

| Variable | Default | Role |
|---|---|---|
| `GSH_ROOT` | code folder | Folder that holds `data/` and `exports/`. Useful to run the server outside Docker without touching another installation's data. |
| `GSH_RUN_AS` | `10001:10001` (image) | Server user in the container (`uid:gid`). The container starts as root, gives `data/` and `exports/` to this user, then leaves root. `0:0` keeps root. No effect outside Docker unless set. |
| `GSH_MEMORY_LIMIT` | `0` | Container memory ceiling in the provided Compose (`mem_limit`), for example `5g` on a 6 GiB machine. `0`: no ceiling. |
| `GSH_MEMORY_SWAP_LIMIT` | `0` | Memory plus swap (`memswap_limit`), for example `9g` with `GSH_MEMORY_LIMIT=5g`. Keep several GiB of swap: a catalogue rebuild reaches the ceiling with its file cache. `0`: Docker's default. |
| `TZ` | `Europe/Paris` (Compose) | Container time zone, used by schedules and logs. |

## Heavy work and memory

Scans, PC and console catalogue rebuilds, the download index and publications go through admission
control: a heavy job waits while a conflicting job runs, or while others run and available memory is
not enough. This control never interrupts a running job. Its state is read in
`GET /api/ops/overview` (`heavyWork`).

| Variable | Default | Role |
|---|---|---|
| `GSH_ADMISSION` | `1` | `0` turns the whole admission control off. |
| `GSH_ADMISSION_MEMORY` | `1` | `0` keeps the conflict rules but no longer looks at memory. |
| `GSH_ADMISSION_RESERVE_MB` | `512` | Memory (MiB) kept free on top of the job's estimated need. |
| `GSH_ADMISSION_<KIND>_MB` | per kind | Estimated need of a kind of job (MiB): `SCAN_INCREMENTAL` 512, `SCAN_FULL` 1536, `PC_BUILD` 2048, `ROM_BUILD` 2560, `ROM_SNAPSHOT` 1024, `DOWNLOAD_INDEX` 512, `PUBLISH` 2048, `BROWSER` 768. |
| `GSH_ADMISSION_MAX_WAIT_MINUTES` | `480` | After this wait, the job starts anyway. `0`: no limit. |
| `GSH_ADMISSION_POLL_SECONDS` | `5` | Interval between two checks while waiting. |
| `GSH_UNIFIED_ISOLATED` | `1` | Rebuilds the PC catalogue in a separate process, which gives all its memory back when it ends. `0`: in the server process. |
| `GSH_ROM_EXPORT_ISOLATED` | `1` | Same for the console catalogue export. |
| `GSH_ROM_SNAPSHOT_ISOLATED` | `1` | Same for the console Discovery snapshot. |
| `GSH_UNIFIED_PROVISIONAL_MIN_AVAILABLE_MB` | `4096` | During a scan, the provisional PC catalogue rebuild waits for this much available memory (MiB). |
| `GSH_UNIFIED_BATCH_DELAY` | `2.0` | Seconds waited to group several finished scans into one rebuild (0.5 to 15). |
| `GSH_UNIFIED_BATCH_MAX_WAIT_MINUTES` | `5` | Maximum wait of this grouping. |
| `GSH_UNIFIED_POST_PROVISIONAL_POLL` | `30` | Check interval (s) after a provisional rebuild. |
| `GSH_SKIP_UNCHANGED_UNIFIED` | `1` | Does not rebuild the PC catalogue when no source changed. `0`: rebuild every time. |
| `GSH_PC_LOAD_WORKERS` | min(4, CPUs) | Processes that load unchanged sources in parallel during the PC catalogue rebuild (about 0.6 GiB each). `0`: sequential loading. |
| `GSH_BUILD_GC_FREEZE` | `1` | Freezes Python's garbage collector during the PC rebuild, once the sources are loaded. `0` turns it off. |
| `GSH_MEMO_MAXSIZE` | `524288` | Size of the rebuild's internal caches (entries per cache). |
| `GSH_LOW_MEMORY_EXPORT_MIN_ITEMS` | `8000` | From this number of versions, exports are streamed rather than built whole in memory. |
| `GSH_MEMORY_TRIM` | `1` | Gives freed memory back to the system after heavy jobs (Linux). |
| `GSH_MEMORY_IDLE_TRIM_MIB` | `1024` | When idle, above this memory (MiB), the server gives freed memory back every 5 minutes, without emptying the caches that serve clients. `0` turns it off. |
| `GSH_CATALOG_ADMIN_IDLE_MINUTES` | `20` | Minutes without a request after which the catalogue view of the Identities page is dropped. `0` keeps it. |
| `GSH_CATALOG_ADMIN_PREWARM` | `1` | Prepares this view after a rebuild, so the next click does not wait. |
| `GSH_ROM_SNAPSHOT_MAX_MIB` | `4096` | Maximum size of the console snapshot (`data/discovery/rom-store.sqlite3`), minimum 256. |
| `GSH_STORE_DOWNLOADS_MAX_MB` | automatic | Maximum size of the download index: 512 MiB, or the catalogue's size if larger. |
| `GSH_DOWNLOAD_INDEX_MAX_DEFER_MINUTES` | `10` | Longest time the build of this index can be deferred. |
| `GSH_STORE_DOWNLOADS_PREWARM` | `1` | Builds the download index at start-up rather than on the first request. |
| `GSH_BROWSE_PREWARM` | `1` | Prepares the first Discovery pages at start-up (read-only). |
| `GSH_SCHEDULER_STARTUP_DELAY_MAX_SECONDS` | `900` | Longest delay before the first scheduled scans after a start, so they do not pile up on index preparation. |

## Server browsers

Some sources and some links need a headless Chromium browser. Each browser holds a slot for its
whole life.

| Variable | Default | Role |
|---|---|---|
| `GSH_BROWSER_SLOTS` | `3` | Maximum number of browsers open at once. `0`: no limit. |
| `GSH_BROWSER_RESERVED_SLOTS` | `1` | Slots never taken by a scan, kept for resolutions asked by clients and account sign-ins. |
| `GSH_BROWSER_CLIENT_WAIT_SECONDS` | `10` | Wait for a slot for a client request; beyond it, the answer is `browser_busy` with a retry delay. |
| `GSH_BROWSER_SCAN_WAIT_SECONDS` | `300` | Wait for a slot for a page read by a scan. |
| `GSH_BROWSER_JS_HEAP_MB` | `256` | JavaScript memory given to each browser. |

## Link resolution and inspection

| Variable | Default | Role |
|---|---|---|
| `GSH_RESOLVER_CONCURRENCY` | `4` | Link resolutions handled at once (1 to 16). |
| `GSH_HOSTER_CACHE_TTL` | `120` | Seconds a host resolution is reused (0 to 900). |
| `GSH_HOSTER_CIRCUIT_FAILURES` | `5` | Successive failures after which a host is paused. |
| `GSH_HOSTER_CIRCUIT_SECONDS` | `120` | Length of this pause. |
| `GSH_FREE_HOSTER_BROWSER_ENABLED` | `1` | Allows the server's browser for free hosts that only need a public button. |
| `GSH_FREE_HOSTER_BROWSER_CLICKS` | `5` | Maximum number of clicks on these pages (1 to 10). |
| `GSH_FREE_HOSTER_BROWSER_TIMEOUT` | `40` | Time limit (s) of such a resolution (10 to 120). |
| `GSH_GOFILE_TOKEN` | *(empty)* | GoFile account token to use instead of a guest account. |
| `GSH_INSPECTION_ROUTE_WAIT_SECONDS` | `8` | Wait for a console archive inspection before answering "in progress" with a retry delay. |
| `GSH_ARIA2_SERVER_PROBE` | `0` | Server-side aria2 dry run. Keep `0` if the resolver is public. |

## Identities and metadata

| Variable | Default | Role |
|---|---|---|
| `GSH_IGDB_CLIENT_ID`, `GSH_IGDB_CLIENT_SECRET` | *(empty)* | Twitch/IGDB credentials, otherwise entered in the interface. |
| `GSH_STEAM_WEB_API_KEY` | *(empty)* | Steam Web API key, otherwise entered in the interface. |
| `GSH_IDENTITY_AUTO_SCAN` | `1` | Matches games with their IGDB or Steam page automatically. |
| `GSH_IDENTITY_EXTERNAL_EXACT` | `1` | Uses exact matches between external ids. |
| `GSH_STEAM_STORE_EXACT` | `1` | Searches the Steam store for an exact title for games still without an identity. |
| `GSH_IDENTITY_STARTUP_RECOVERY_MAX_FAILURES` | `2` | Stops the automatic start-up reindex after this many successive interruptions. Manual reindex stays available. |
| `GSH_IDENTITY_REINDEX_ON_STARTUP` | automatic | `1` forces a reindex at every start, `0` forbids it. By default, only when the export is missing or stale. |
| `GSH_SOURCE_YEAR_PAGES` | `800` | Source pages read per pass to learn the release year of games still without an identity (each page once). `0` turns it off. |
| `GSH_IDENTITY_DIAG_KEEP` | `5` | Number of identity diagnostic reports kept (2 to 20). |
| `GSH_IGDB_MAX_RPS` | `3.2` | IGDB requests per second (0.5 to 3.8). |
| `GSH_IGDB_SHARED_RATE` | `1` | Shares this pace between all the installation's processes, separate rebuilds included. |
| `GSH_IGDB_TITLE_WORKERS` | `8` | IGDB title searches run in parallel. |
| `GSH_IGDB_TITLE_MAX_PER_PASS` | `50000` | Maximum title searches per pass. |
| `GSH_IGDB_HTTP_RETRIES` | `4` | Retries of a failed IGDB request (0 to 8). |
| `GSH_IGDB_RETRY_BACKOFF` | `0.8` | Base delay (s) between these retries. |
| `GSH_IGDB_METADATA_BATCH_DELAY` | `0.30` | Pause (s) between two batches of IGDB metadata. |
| `GSH_STEAM_ARTWORK_CHECKS` | `1` | Checks Steam images online for games without a cover. `0`: cache only. |
| `GSH_ENRICH_IDENTITY_MEDIA` | `1` | Adds their identity's images and metadata to versions. |
| `GSH_ROM_DESCRIPTION_LANGUAGES` | `fr,de,es,it,pt,en` | Languages of the Wikipedia descriptions of console games. |
| `GSH_ROM_NAME_LANGUAGES` | `en,fr,de,…` | Languages of the official names (Wikidata) used to match console games. |
| `GSH_ROM_DESCRIPTION_PAUSE_SECONDS` | `1.0` | Pause between two Wikipedia reads. |
| `GSH_ROM_DESCRIPTION_SPARQL_PAUSE_SECONDS` | `5.0` | Pause between two Wikidata queries. |
| `GSH_ARCADE_DIRECTORIES` | `1` | Daily pass that reads the directory of arcade archives to check their ROM sets. |
| `GSH_SYSTEM_METADATA_BACKGROUND` | `1` | Refreshes BIOS and firmware metadata in the background (every 6 h). |
| `GSH_DISCOVERY_RANKINGS_BACKGROUND` | `1` | Refreshes Discovery's IGDB rankings in the background. |

## Scans

| Variable | Default | Role |
|---|---|---|
| `GSH_SCRAPER_WORKERS` | `4` | Scans run at once (1 to 8). |
| `GSH_SCRAPER_MEMORY_CAP` | `1` | On a small machine, lowers this number by memory: 1 under 5 GiB, 2 under 10 GiB. `0` turns it off. |

## Images

| Variable | Default | Role |
|---|---|---|
| `GSH_MEDIA_CACHE_MAX_GIB` | 20 (8 on ARM) | Image cache quota. |
| `GSH_MEDIA_PREFETCH_WORKERS` | 4 (2 on ARM) | Image downloads in parallel during prefetch (1 to 12). |
| `GSH_MEDIA_INTERACTIVE_FETCH_SECONDS` | `8` | Time given to an image asked by a client, fallback included. |
| `GSH_MEDIA_OPTIMIZE` | interface setting | WebP conversion and downscaling of oversized images (on by default). |
| `GSH_MEDIA_WEBP_QUALITY` | interface setting | WebP quality (82 by default). |
| `GSH_MEDIA_TRACE_TIMING` | `0` | Logs the timing details of every image request, not only those above 200 ms. |
| `GSH_INFER_MEDIA_CLIENT_IP` | `0` | Old behaviour: assigns an image request to the client that called the API from the same IP address. Can be wrong behind a proxy. |

The `X-GSH-Client` and `X-GSH-Client-Version` headers sent by clients are used for monitoring in the
interface; they are not authentication.

## Publication

| Variable | Default | Role |
|---|---|---|
| `GSH_PUBLISH_GIT_USERNAME` | *(empty)* | Git user name to publish into an organisation repository. |
| `GSH_PUBLISH_GIT_THRESHOLD_MIB` | `64` | Above this size, publication goes through Git rather than the forge's API (8 to 512). |
| `GSH_PUBLISH_HTTP_RETRIES` | `2` | Retries of a failed upload (0 to 5). |
| `GSH_PUBLISH_READ_TIMEOUT_SECONDS` | automatic | Minimum time allowed for the forge's answer; by default computed from the upload size. |
| `GSH_PUBLISH_WRITE_TIMEOUT_SECONDS` | automatic | Minimum time allowed for sending; by default computed from the size. |

## Maintenance

| Variable | Default | Role |
|---|---|---|
| `GSH_SELF_UPDATE_ENABLED` | `0` | Allows code updates from the interface. |
| `GSH_STATE_BACKUP_MAX_ARCHIVE_MIB` | `8192` | Maximum size of an imported backup archive. |
| `GSH_STATE_BACKUP_MAX_UNCOMPRESSED_MIB` | `32768` | Maximum size once uncompressed. |
| `GSH_STATE_BACKUP_MAX_MEMBERS` | `250000` | Maximum number of files in the archive. |
| `GSH_STATE_BACKUP_MAX_RATIO` | `1000` | Highest compression ratio accepted. |
| `GSH_STATE_BACKUP_MIN_FREE_MIB` | `1024` | Free space kept during the import. |

## Development

| Variable | Default | Role |
|---|---|---|
| `GSH_SYNC_CATALOG_HEADERS` | `0` | Updates the catalogues' header during start-up rather than in the background. |
| `GSH_SYNC_ROM_REBUILD` | `0` | Rebuilds the console catalogue during start-up rather than in the background. |

`GSH_BOOTSTRAP_MANAGED` and `GSH_BOOTSTRAP_PATH` are set by `bootstrap.py` for updates from the
interface: do not set them by hand.
