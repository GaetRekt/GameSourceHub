# GameSourceHub documentation

[Français](README.md) · **English** · [← Back to the project](../README.en.md)

Every document exists in French (`NAME.md`) and English (`NAME.en.md`), with a link to the other at the top.

## Getting started

| Need | Guide |
| --- | --- |
| Discover the project: what it does, what it does not do, screenshots | [README](../README.en.md) · [README en français](../README.md) |
| Install an instance, set it up, update it | [Installation](INSTALLATION.en.md) |
| Know every environment variable | [Environment](ENVIRONMENT.en.md) |
| Understand the code, the data and the flows | [Architecture](ARCHITECTURE.en.md) |
| Monitor, diagnose, troubleshoot | [Operations](EXPLOITATION.en.md) |
| Write, export, import or translate a source | [Writing a source](SOURCES.en.md) · [example extension](examples/example-json-feed/README.en.md) |
| Know which link hosts are handled | Link hosts |
| Change the code and run the tests | [Contributing](CONTRIBUTING.en.md) |
| Report a security problem | [Security](SECURITY.en.md) |
| Know the licences and the provenance of the data | [Provenance and licences](PROVENANCE_ET_LICENCES.en.md) |

## Integrating a client

| Topic | Reference |
| --- | --- |
| Overview of routes and contracts | [API and integrations](CLIENT_API.en.md) |
| PC store: Discovery, records, releases | [PC Discovery](DISCOVERY_STORE_API.en.md) |
| Consoles and ROMs: content types, records, variants | [ROM content](ROM_CONTENT_API.en.md) |
| Exported catalogue file | [Catalogue contract](CATALOG_CLIENT_CONTRACT.en.md) |
| Multi-part downloads and mirrors | [Multipart](MULTIPART_GAMEDECK_API.en.md) |
| Produce your own catalogue with another tool | [Custom source](CUSTOM_CATALOG_SOURCE.en.md) |
| Contract changes, version by version since 0.1.311 | Client contract log |

The capabilities announced by the API (`/api/discovery/bootstrap`, `/api/rom-discovery/bootstrap`) are authoritative for the instance queried. A version note describes the state when it was published; it does not replace the guides above.

## Contract notes by version

Notes older than the client contract log, kept because they describe in detail a contract still in force. Sorted from newest to oldest.

| Version | Note |
| --- | --- |
| 0.1.295 | Human step (CAPTCHA) on PC, local system imports and updates tied to a base |
| 0.1.293 | ROM supplements (updates, DLC): separate selection and acquisition |
| 0.1.288 | Diagnosing calls: traces, operations and error codes |
| 0.1.285 | Libretro cores and historical systems |
| 0.1.283 | ROM formats, archive inspection and dependencies |
| 0.1.282 | Console game install authorisation |
| 0.1.281 | Console game acquisition (`gameAcquisition`) |
| 0.1.280 | Launch modes, controls and relay diagnostics |
| 0.1.277 | ROM availability filters and optional BIOS |
| 0.1.275 | System archives linked to needs |
| 0.1.274 | Versions, dates and constraints of system files |
| 0.1.269 | Emulator prerequisites and imports |
| 0.1.262 | Execution domain of versions and GameDeck / ROMDeck contracts |
| 0.1.248 | Provenance of PC releases (`sourceIdentity`) |
| 0.1.246 | Choosing a PC release without loading the whole catalogue |

## History and third-party components

- [Changelog](../CHANGELOG.en.md): every version.
- [Third-party notices](notices/) and [third-party components](third-party/).
