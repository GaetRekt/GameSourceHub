# Multi-part downloads and mirrors

[Français](MULTIPART_GAMEDECK_API.md) · **English** · [Contents](README.en.md) · [API and integrations](CLIENT_API.en.md)

A release can need several files (the parts of an archive) and offer each file on several hosts (mirrors). This page explains how the download unit describes them, so that a client downloads each part once and not every mirror. Contract introduced in 0.1.237, additive extension of download-options-v1. The single-item `/api/store-downloads/releases/{release_id}` and the resolver responses expose `download_options.display_contract_version=1`. Discovery capabilities announce `downloadTopologyDisplayVersion=1` and `multipartMirrorsExplicit=true`.

## Selection

An option is an alternative plan. Its `required=true` groups are all needed; in each `selection=one` group, choose ONE candidate from `uri_ids`, never all its mirrors. `selection_policy=all_required_groups_one_candidate_each` spells this rule out. Groups have a stable `id` within the scope of the option and the release. The `part_index` number is not a global file identity.

Example: two groups Part1 and Part2, each holding a link on A and a link on B, stand for two needed files and four candidates. Downloading Part1/A + Part2/A is a plan; downloading the four candidates would be a duplicate. Conflicting sizes or hashes block automatic selection (`selection_blocked`, `issues`, readiness unavailable) without removing the links.

## GameDeck display

Single-item options give `requiredGroupCount`, `candidateCount`, `requiresResolvedFileListing`. Each group exposes displayLabel, candidateCount, candidates (references without a copied URL), mirrorVerification. Each URI/target exposes displayLabel, hosting and selectionGroups: optionId/groupId, partIndex/partTotal and candidate position/count. Positions are for display, not for caching or identity.

`hosting.entryHost` is the entry domain; `declaredHoster` only comes from a recognised source label; `destinationHost` stays null and `requiresResolution=true` while a container still has to be resolved. Do not show a link shortener as the final host, or DataNodes as a verified destination, on the label alone. `verification=url_only` describes an address, not a downloaded file. Byte equivalence of the mirrors stays unverified.

Single-item labels include the host to tell mirrors apart, even on old clients using label; sourceLabel keeps the original label when needed. The historical mirror numbers ("Mirror1/2", "DataNodes1/2", etc.) without a filename came from the position of the links in a paragraph: they do not prove archive parts. These links become separate container alternatives, to resolve before the files are known. A real multipart filename or an explicit Part1/2 source marker is kept.

## Identities and limits

No distinct URL is removed on the mere equality of the name or the part number. Signed URLs with different values stay distinct; resolver button fragments are taken into account. Identity duplicates are removed from plans/targets and reported through duplicateUriEntriesRemoved / duplicateTargetEntriesRemoved; mirrors stay.

release_id, canonical_game_id and uri_id are kept. The new labels/candidates/hosting do not invalidate selectionIdentity.releaseRevision: it ignores the groups' display fields. The old wrong plans of this kind really change composition: run a fresh preflight and keep the files already downloaded; do not keep a choice from the old plan on a mere numeric index.

The new detailed fields are limited to single-item/runtime responses. The full catalogue keeps compact references, group ids and the selection policy. The API reads existing data correctly right away; the normal rebuild of the exports updates the catalogue topology and the index counters.

No resolution on read, automatic download, availability guarantee or proof of binary identity. Sizes stand for the listed groups once each, not the sum of the mirrors nor a verified installed size. Missing parts or conflicts stay explicit.


## Part detection

Since 0.1.239, the instalment number in the title, a season 96/97 or a version range are not volumes. The suffixes of real partN.rar/7z/zip and .7z.001 archives keep priority; the game's title is taken into account so that GamePart2.part1.rar is not mistaken for a part 2. A torrent's name does not define several mandatory transfers. URI ids are kept; plans that are really corrected need a new preflight.
