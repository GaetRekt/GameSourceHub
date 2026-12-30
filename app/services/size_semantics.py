"""Minimum (selective) repack sizes are not download sizes (0.1.311, GameDeck GD-GSH-BO2).

FitGirl writes « Repack Size: from 8.4 GB [Selective Download] »: the smallest selection,
optional language/bonus parts excluded. The full torrent for Black Ops II was 28.3 GB while
8.4/7.8 GB was announced as the download size. Such a value is exposed as a minimum and
the download size becomes unknown instead of wrong.
"""
from __future__ import annotations

import re

_FROM = re.compile(r'(?i)\brepack\s+size\s*:\s*from\s+([0-9]+(?:[.,][0-9]+)?\s*(?:kb|mb|gb|tb))')
_ORIGINAL = re.compile(r'(?i)\boriginal\s+size\s*:\s*([0-9]+(?:[.,][0-9]+)?\s*(?:kb|mb|gb|tb))')
_SELECTIVE = re.compile(r'(?i)\bselective\s+download\b')


def evidence(row: dict) -> dict | None:
    extra = row.get('extra') if isinstance(row.get('extra'), dict) else {}
    flagged = (extra.get('repack_size_minimum') is True or extra.get('selective_download') is True
               or row.get('size_minimum') is True or str(row.get('size_text') or '').strip().lower().startswith('from '))
    texts = [str(row.get(k) or '') for k in ('description', 'summary', 'excerpt')] + [str(extra.get('repack_size_text') or '')]
    text = ' '.join(t for t in texts if t)[:20000]
    minimum = _FROM.search(text)
    if not (flagged or minimum):
        return None
    # 0.1.445: read after the early return; most rows have neither and this scan of up to
    # 20 KB of description was thrown away (about 15 % of a download-index build locally).
    selective = bool(_SELECTIVE.search(text)) or extra.get('selective_download') is True
    from app.catalog import parse_size_bytes
    original = _ORIGINAL.search(text)
    return {'minimumDownloadBytes': parse_size_bytes(minimum.group(1).replace(',', '.')) if minimum else None,
            'originalSizeBytes': parse_size_bytes(original.group(1).replace(',', '.')) if original else None,
            'selectiveDownload': selective, 'sourceText': minimum.group(0)[:80] if minimum else None}


def apply(result: dict, row: dict) -> dict:
    info = evidence(row)
    if not info:
        return result
    minimum = info['minimumDownloadBytes'] or result.get('size_bytes')
    result['sizes'] = {**(result.get('sizes') or {}), 'downloadBytes': None, 'fullDownloadBytes': None, 'minimumDownloadBytes': minimum,
                       'originalSizeBytes': info['originalSizeBytes'], 'selectiveDownload': info['selectiveDownload'],
                       'confidence': 'minimum', 'provenance': 'source_minimum_repack_size', 'verified': False,
                       'usableAsVerifiedDiskBudget': False, 'sizeSemanticsVersion': 1}
    result['size_bytes'] = None
    result['sizeMeaning'] = 'minimum_selective_repack_size'
    for option in (result.get('download_options') or {}).get('options') or []:
        sizes = option.get('sizes') or {}
        if sizes.get('provenance') in ('release_single_magnet', 'source', None) and sizes.get('downloadBytes') in (minimum, None):
            option['sizes'] = {**sizes, 'downloadBytes': None, 'minimumDownloadBytes': minimum, 'confidence': 'minimum',
                               'provenance': 'source_minimum_repack_size', 'verified': False}
    return result


def list_sizes(item: dict, info: dict | None, *, known: bool = True) -> dict:
    """0.1.438 (GameDeck GD-GSH-SIZE-SCOPE-20261203): the release list says what ``size_bytes``
    measures, like the download detail. A « from X » selective repack size is a minimum: it
    leaves ``size_bytes`` (null) for ``sizes.minimumDownloadBytes``; the full size is then
    unknown to GameSourceHub (the source does not state it)."""
    declared = item.get('size_bytes')
    if not known:
        # The download index (where the « from X » mark is kept) is being prepared: say nothing.
        item['sizeMeaning'] = None
        return item
    if info:
        minimum = info.get('minimumDownloadBytes') or info.get('declaredBytes') or declared
        item['sizes'] = {'downloadBytes': None, 'fullDownloadBytes': None, 'minimumDownloadBytes': minimum,
                         'originalSizeBytes': info.get('originalSizeBytes'), 'selectiveDownload': info.get('selectiveDownload'),
                         'confidence': 'minimum', 'provenance': 'source_minimum_repack_size', 'verified': False,
                         'usableAsVerifiedDiskBudget': False, 'sizeSemanticsVersion': 1}
        item['size_bytes'] = None
        item['sizeMeaning'] = 'minimum_selective_repack_size'
    else:
        item['sizeMeaning'] = 'declared_release_size' if declared else None
    return item
