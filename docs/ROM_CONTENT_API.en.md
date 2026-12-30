# Console content types

[Français](ROM_CONTENT_API.md) · **English** · [Contents](README.en.md) · [API and integrations](CLIENT_API.en.md)

The console catalogue does not hold games only: it also lists BIOS, firmware, utilities and demos. This page explains how the console Discovery API tells them apart. This contract dates from 0.1.236; it is additive: without a parameter, views show games only (`content_type=game`), and no import of the full catalogue is needed.

`GET /api/rom-discovery/games?content_type=bios&limit=24&offset=0`

The `content_type` parameter accepts `game`, `bios`, `firmware`, `utility`, `demo`, `all` on the games, facets, detail and releases routes. The detailPath/releasesPath links keep the filter; use these links and add the paging parameters with a URL parser. Page totals apply to the chosen filter. The global `gameCount`/`releaseCount` stay the game counters; `quality.contentTypeCounts` counts variants per type, not families or files. Variant sorting follows the requested type.

Capabilities: `contentClassificationVersion=1`, `defaultContentType=game`, `contentTypes`, `systemAssetsSeparated=true`, `downloadsContentTypes=[game]`. System files go through their own path, [`/api/rom-discovery/system-assets`](CLIENT_API.en.md#system-files-for-romdeck), announced by `supportsSystemAssetInstall=true`. `firmwareProvided=false` stays accurate: the server itself neither provides nor installs firmware.

Cards expose `content_type`, `content_label`, `is_system_asset`, `is_playable_game`, `content_verified=false` and `gameInstallSupported`. `all` groups the different types in one list; each card keeps its real type and its own install capability. Single releases give the precise type and its provenance (`source_metadata`, `title_marker`, `default_unverified`), as well as `intended_use`. A classification describes an indication from the source or the title; it certifies neither the content of the bytes, nor an emulator's support, nor the legitimacy of a system file.

In these lists, BIOS, firmware and utilities stay apart from the game install path: `downloadsPath=null`, `gameInstallSupported=false`. Their listed links can be counted without making them installable. Demos can also be browsed separately, without extending the current download contract. No download or emulator setting is started. The single-item endpoints still refuse non-game content.

Declared positive sizes are projected from catalog_size or the single artefact; several artefacts are neither added up nor treated as mirrors without evidence. `sizes.downloadBytes` is separate from `installedBytes=null`, with `payloadVerified=false`. Unknown stays null.

Exports keep system rows with an explicit type; enrichment across families no longer mixes games and system content. Rebuilding the snapshot applies the classification to the historical catalogue without a remote scan or any change to the source manifests. The rebuild does not extend collection coverage.
