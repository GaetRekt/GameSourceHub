"""Release language claims, separate from system requirements and delivered files."""
from __future__ import annotations
import re

_REQUIREMENT = re.compile(r'(?i)(?:\brequires?\s+(?:windows(?=\s|\d|$)|linux\b|mac\s*os\b|macos\b|(?:32|64)[- ]?bit\b)|\b(?:system|minimum)\s+requirements?\s*:|\b(?:os|operating\s+system)\s*:)')
_MULTI = re.compile(r'(?i)\bMULTI\s*[-:]?\s*(\d{1,3})\b')


def _strings(value):
    if not isinstance(value, list): return []
    return [str(x).strip()[:256] for x in value[:64] if isinstance(x,str) and x.strip() and not any(ord(c)<32 for c in x)]


def describe(row):
    from app.catalog import normalize_languages, extract_language_count
    raw = _strings(row.get('languages'))
    named, labels, requirements, counts = [], [], [], []
    removed_requirement_labels = 0
    extra = row.get('extra') if isinstance(row.get('extra'),dict) else {}
    for text in raw:
        match = _REQUIREMENT.search(text)
        if match:
            requirements.append(text[match.start():].strip())
            text = text[:match.start()].strip(' ,;|/–-')
        if not text:
            if match: removed_requirement_labels += 1
            continue
        labels.append(text)
        for match in _MULTI.finditer(text):
            count = int(match.group(1))
            if 1 <= count <= 200: counts.append(count)
        text = _MULTI.sub('',text).strip(' []()')
        if text and not re.fullmatch(r'(?i)multi',text): named.append(text)
    named = normalize_languages(named)
    declared = row.get('language_count')
    declared = declared if isinstance(declared,int) and not isinstance(declared,bool) and 1<=declared<=200 else None
    published_count = declared
    # A previously computed list length may include a requirement as a language.
    if removed_requirement_labels and declared == len(raw): declared = None
    provenance = 'catalogue_field' if declared else None
    unique_counts = set(counts)
    if not declared and len(unique_counts)==1:
        declared = next(iter(unique_counts)); provenance = 'source_multi_label'
    if not declared:
        declared = extract_language_count(row.get('title'))
        if declared: provenance = 'title_multi_tag'
    for value in _strings(row.get('system_requirements') or extra.get('system_requirements')):
        if value not in requirements: requirements.append(value)
    multi = row.get('multi_language')
    if not isinstance(multi,bool): multi = None
    if declared: multi = declared > 1
    elif named: multi = len(named)>1
    elif requirements: multi = None
    return {'namedLanguages':named,'namedLanguageCount':len(named),
        'languageLabels':list(dict.fromkeys(labels)), 'systemRequirements':list(dict.fromkeys(requirements))[:32],
        'declaredLanguageCount':declared,'declaredCountProvenance':provenance,
        'catalogLanguageCount':published_count,'multiLanguage':multi,
        'deliveredLanguages':None,'deliveredLanguageCount':None,
        'provenance':'source_metadata','scope':'release','verified':False}
