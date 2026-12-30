"""Client projection; durable source manifests retain recovery/provenance metadata.

Never change opaque transport descriptors, false/zero values, or unknown extension
fields. Only documented redundant aliases and server bookkeeping are removed.
"""
from __future__ import annotations

# These fields describe scraping/enrichment, not the game or its installation.
SERVER_EXTRA = frozenset({
    'metadata_sources', 'igdb_name', 'source_title',
    'language_count_source', 'size_source', 'version_source', 'mode_source',
    'release_group_source', 'dlc_source', 'mode_evidence', 'source_priority',
    'hydra_feed_url', 'hydra_feed_source_id', 'hydra_feed_name', 'hydra_import',
    'identity_igdb_crosswalk', 'identity_review_resolution_v50',
    'identity_review_sensitive_v50', 'package_migration_v170',
    'gog_product_ownership_cleanup_v54', 'cross_title_merge_repair_v174',
    'invalid_store_ids', 'metadata_conflicts', 'source_release_year', 'identity_stated_year_doubt',
})
# Identity is promoted to the root by CatalogItem.manifest_dict(). Keep extensions
# and conflicting values rather than choosing between them silently.
IDENTITY_KEYS = frozenset({'canonical_game_id','canonical_title','display_title',
    'release_id','match_method','confidence','binding_version'})

def _present(value):
    return value is not None and value != '' and value != [] and value != {}

# An empty value that is an answer in itself: « the source does not say what these files are for ».
KEEP_EMPTY = frozenset({'payload_platforms'})

def public_catalog_item(row: dict) -> dict:
    out = {k: v for k, v in row.items() if _present(v) or (k in KEEP_EMPTY and v == [])}
    extra = row.get('extra')
    if isinstance(extra, dict):
        clean = {}
        for key, value in extra.items():
            if key in SERVER_EXTRA or not _present(value):
                continue
            if key in out and type(value) is type(out[key]) and value == out[key]:
                continue
            if key == 'identity' and isinstance(value, dict):
                value = {k: v for k, v in value.items() if _present(v) and not (
                    k in IDENTITY_KEYS and k in out and type(v) is type(out[k]) and v == out[k])}
            if _present(value):
                clean[key] = value
        if clean:
            out['extra'] = clean
        else:
            out.pop('extra', None)
    return out


def public_catalog_document(document: dict) -> dict:
    return {**document, 'items': [public_catalog_item(row) for row in document.get('items', [])]}
