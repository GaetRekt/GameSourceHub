# API and integrations

[Français](CLIENT_API.md) · **English** · [Contents](README.en.md) · [Architecture](ARCHITECTURE.en.md)

This page gives the overview of the API the clients read (GameDeck for PC games, ROMDeck for
consoles): where to start, in which order to call the routes, and how to react to errors. The full
list of routes and their parameters is served by the instance itself, at `/docs` and
`/openapi.json`.

## Choosing the right domain

| Need | Entry point |
| --- | --- |
| Health and version | `GET /healthz` |
| PC store | `GET /api/discovery/bootstrap` |
| Console store | `GET /api/rom-discovery/bootstrap` |
| BIOS, firmware and key needs | `GET /api/rom-discovery/system-assets` |
| Sources of system metadata | `GET /api/rom-discovery/system-sources` |
| Coverage of emulator profiles | `GET /api/rom-discovery/system-emulators` |
| Coverage by console | `GET /api/rom-discovery/platform-coverage` |
| Known standalone emulators | `GET /api/rom-discovery/standalone-emulators` |
| Installable cores listed | `GET /api/rom-discovery/core-components` |
| Link resolution and known hosts | `GET /api/download-resolver/capabilities` |
| Images | `GET /api/media/capabilities` |

The capabilities return the paths to follow. Do not build a client protocol from a source's
displayed name alone: it can be renamed in the console, while the identifiers (`source_id`,
`sourceIdentity.id`, release ids) do not change.

## PC and console flow

1. Read the bootstrap and keep its capabilities and revisions (`catalogRevision`, `systemCatalogRevision`).
2. Follow the `home`, `games`, `facets` or `families` paths and page with `limit`/`offset`.
3. Choose the record, then its console or edition, its source and its release.
4. Ask for this release's download unit (`/api/store-downloads/releases/{id}` or
   `/api/rom-store-downloads/releases/{id}`) with the announced ids and revisions.
5. Resolve the links if needed (`POST /api/download-resolver/resolve`), then apply consent,
   download, check and install on the client's side.

The full catalogue stays available for the uses that need it, but it is not needed to browse
Discovery. A displayable card or a well-formed link is not a ready install: the real state is
described by readiness and by resolution.

## System files for ROMDeck

| Route | Contract |
| --- | --- |
| `GET /api/rom-discovery/system-assets` | Separate list, filters by console, emulator, source and type; versions and dates |
| `GET /api/rom-store-downloads/system-assets/{requirement_id}` | Acquisition candidates and local preparation |
| `GET /api/rom-discovery/system-assets/{requirement_id}/import-contract` | Import tied to the emulator, its version, the adapter and the packaging |
| `GET /api/rom-discovery/system-assets/{requirement_id}/acquisition-references` | Archives linked to the file sought, to be inspected locally |
| `GET /api/rom-store-downloads/core-components/{component_id}` | Preflight of a core for an architecture, an ABI and a packaging |

Depending on the route, the context includes `platform`, `emulator`, `emulator_version`,
`adapter_id`, `packaging` and `system_revision`. Documented aliases are normalised (for example
`ryubing` to `ryujinx` for metadata), without an alias counting as a runtime certification.

Archive references are deduplicated by exact URL, with all their source plans. An archive's plan is
generic; the import contract stays that of the requested emulator.

## Errors and unknown state

| Response | Client action |
| --- | --- |
| 401 | Check authentication and the public access asked for |
| 404 | Missing reference; refresh the selection if it is old |
| 409 with `refreshRequired` | Refresh capabilities and revision, then make the choice again |
| 409 `system_acquisition_unavailable` | No direct file; follow `acquisitionArchiveReferencesPath` when present, or import locally |
| 503 `index_preparing` and `Retry-After` | Index being prepared (possibly deferred by other heavy work): retry after the delay, without clearing the last valid state |
| `browser_busy` with `retry_after_seconds` | The server's browser is briefly busy; this is not a link failure |
| `unknown` or `null` | Information not known; local inspection or an explicit choice is needed |

Keep the checks on identity, size and hash, format, paths and destination. For a key imported by the
user, no universal hash can be required: the contract describes the syntax, the required names and
the local checks. The minimum generation a game needs cannot be deduced from its date or from an
archive's name.

An error response carries a trace id (`traceId`, header `X-GSH-Trace-Id`); `GET /api/client-activity/traces/{trace_id}` gives the server-side
details of a call (see the 0.1.288 note below).

## Reporting a dead link

`POST /api/link-reports` lets a client report a link that does not work. GameSourceHub checks the
link again and reads the source's page again before excluding it; it never relies on the report
alone. An excluded link disappears from the published catalogues within minutes, without a full
rebuild, and comes back the same way if it works again. The contract details are in the
client contract log.

## Custom source

A third party can produce, with its own tool, a catalogue that GameDeck reads as if it came from
GameSourceHub: see [Custom source](CUSTOM_CATALOG_SOURCE.en.md), which also lists the differences
with GameSourceHub's export.

## Detailed contract notes

These notes describe in detail parts of the contract introduced before the client contract log.
Later changes are in the log.

| Topic | Note |
| --- | --- |
| Choosing a PC release without the full catalogue | 0.1.246 |
| Provenance of PC releases (`sourceIdentity`) | 0.1.248 |
| Execution domain of versions | 0.1.262 |
| Emulator profiles and imports | 0.1.269 |
| Versions and dates of system files | 0.1.274 |
| System archives linked to needs | 0.1.275 |
| ROM availability filters (`has_candidates`, `available_only`) | 0.1.277 |
| Launch modes, controls and relay diagnostics | 0.1.280 |
| Preparing console game acquisition; for "With a candidate version", use `has_candidates=true&available_only=false` | 0.1.281 |
| Console install authorisation | 0.1.282 |
| ROM formats and archive inspection | 0.1.283 |
| Historical cores and systems | 0.1.285 |
| Diagnosing calls: traces, operations, error codes | 0.1.288 |
| ROM supplements (updates, DLC): separate selection and acquisition | 0.1.293 |
| Human step (CAPTCHA) on PC, local system imports, updates tied to a base | 0.1.295 |
