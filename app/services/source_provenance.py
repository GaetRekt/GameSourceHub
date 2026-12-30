"""Published source identifiers only; never infer repack identity from titles/labels."""
from __future__ import annotations
import re


def published_source_id(row):
    value = row.get('source_id')
    if value is None and isinstance(row.get('extra'), dict):
        value = row['extra'].get('source_id')
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', value) else None


def source_identity(source_id, name, *, conflict=False):
    return {'id': source_id, 'name': str(name or '')[:128] or None,
        'state': 'conflict' if conflict else 'known' if source_id else 'unknown',
        'provenance': 'published_source_id' if source_id else None,
        'inferred': False, 'scope': 'configured_catalog',
        'requiresConfiguredOrigin': True, 'automaticSourceSwitchAllowed': False}
