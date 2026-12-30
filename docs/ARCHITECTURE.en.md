# Architecture and data

[Français](ARCHITECTURE.md) · **English** · [Contents](README.en.md) · [API](CLIENT_API.en.md)

## From the source site to the store

```mermaid
flowchart TD
  P[Source extensions] --> M[Source manifests]
  M --> I[Normalisation and identities]
  I --> E[Enrichment and media]
  E --> C[Catalogues and exports]
  C --> S[PC / ROM Discovery snapshots]
  S --> A[Paged API and plans]
  B[BIOS / firmware / core metadata] --> A
  A --> L[Clients: acquisition, import and runtime]
```

Sources are extensions installed in `data/sources/` and loaded by `app/source_packages.py`; the repository ships none ([Writing a source](SOURCES.en.md)). `app/plugins/` holds the SDK they build on. The `app/services/` services handle identity, projections, media, links and system contracts among other things. `app/main.py` and the routers expose the APIs; templates and static files build the web interface.

## Identities and variants

A game record and a release do not name the same thing. The record presents the title and its metadata; a release states a console, a source, a region, a language, a format and artefacts. Families group editions when a confirmed IGDB identity allows it. Do not merge files or install choices on the displayed title alone.

Published ids, sources and revisions keep the context. A source filter can name the origin of a variant; the exact choice of artefacts needs the preflight and its context. Parts of the same archive, mirrors and hosts are different roles.

## Persistent data and projections

| Set | Role |
| --- | --- |
| Source manifests/catalogues | Keep the results and their provenance |
| SQLite state and settings | Jobs, configuration, bindings and application history |
| Discovery index | Serve search, filters and paging; derived projections |
| Media register/cache | Share and reuse images without downloading the same resource each time |
| System metadata | Describe emulator needs, versions, files and acquisition methods |
| Exports | Deliver the catalogues to clients or publish them |
| Link health (`data/link-health.sqlite3`) | Recent link observations, client reports, temporary exclusions |

Building a derived index does not justify deleting source data. Full catalogues can be large: the paged API avoids transferring them whole to browse.

## Heavy work and memory

The server fits on a small machine because heavy jobs do not pile up:

- **Admission control** (`app/services/admission.py`). Before starting, a scan, a rebuild, the
  download index or a publication waits for its turn. It waits while a conflicting job runs, or while
  others run and the container's available memory is not enough. Nothing is interrupted. The state is
  read in `GET /api/ops/overview` (`heavyWork`).
- **Rebuilds in a child process** (`app/services/child_build.py`). The PC catalogue rebuild, the
  console export and the console Discovery snapshot run in a separate Python process, which gives all
  its memory back when it ends. On a memory overflow, the kernel stops that process, not the server,
  and the rebuild is retried.
- **Link re-filtering** (`app/services/link_refresh.py`). When a link enters or leaves an exclusion,
  the public exports are re-filtered from their unfiltered copy (`data/unified/`), without a full
  rebuild. If a copy is missing or stale, the server falls back to the rebuild.
- **Browser slots** (`app/services/browser_slots.py`). The server's Chromium browsers are limited in
  number; one slot is always kept for client requests.

In the Docker image, the server runs as an unprivileged user (`10001:10001`); the container only
starts as root to give it `data/` and `exports/`. The matching settings are in
[Environment](ENVIRONMENT.en.md).

## Revisions and publication

The client keeps `catalogRevision` for games and `systemCatalogRevision` for system assets. A 409 response can ask for a new bootstrap and a new choice; do not silently retry an old plan against different data. Selection/import responses are private and not cached when they depend on the client's context.

## The checks are separate

The `provider_authority` certification states the designated trusted provider. It does not make up a SHA256, does not prove the members of an archive and does not test an emulator. `contentVerified`, the expected hashes, the file/archive scope, the import context and local readiness describe other evidence.

For key archives, the acquisition plan describes the source and the limits of the transfer; the import contract describes the file sought and the target emulator. Their link is explicit, but the presence and generation of the keys must still be inspected locally without sending their values.
