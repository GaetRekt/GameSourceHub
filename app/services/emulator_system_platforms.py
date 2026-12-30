"""0.1.428 (ROMDeck GSH-ROM-20261202-102): which consoles each emulator profile covers.

RetroBIOS lists, for each emulator profile, the consoles it emulates (``systems``). Until
0.1.427 the coverage API only named the platforms of a profile's documented requirements
(BIOS, firmware, keys): the 410 profiles that need no external file (Stella, Beetle VB,
DOSBox Pure, Fuse…) were published with ``platforms: []``, so a client could not tell that
the Atari 2600 or the Virtual Boy had a known emulator. ``systemPlatforms`` now says it,
next to ``platforms`` whose meaning does not change.

Mapping is exact only: the requirement table of the collector (``SYSTEMS``), the catalogue's
own platform aliases, then a short table of verified equivalents. A category
(``handheld-electronic``) or a neighbouring model (``epochcv``, the Cassette Vision, is not
the Super Cassette Vision) is never mapped; it stays in ``unmappedSystems``.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

_TABLE = Path(__file__).with_name('rom_emulator_systems.json')

# RetroBIOS name -> catalogue platform, checked one by one on 2 December 2026.
EXACT = {
    'atom': 'acornatom', 'acorn-bbc-micro': 'bbcmicro', 'bbc-micro-b': 'bbcmicro', 'bbc-micro-bplus': 'bbcmicro',
    'elektronika-bk': 'bk', 'camplynx': 'camputerslynx', 'coco': 'coco', 'crvision': 'creativision',
    'dragon32': 'dragon32', 'enterprise-128': 'enterprise', 'enterprise-64': 'enterprise',
    'enterprise-64-128': 'enterprise', 'fm7': 'fm7', 'gamepark-gp32': 'gp32', 'ngage': 'ngage', 'oric': 'oric',
    'commodore-plus4': 'plus4', 'casio-pv1000': 'pv1000', 'casio-pv2000': 'pv2000', 'scv': 'scv',
    'mz700': 'sharpmz700', 'supracan': 'superacan', 'supergrafx': 'supergrafx', 'nec-supergrafx': 'supergrafx',
    'ti99': 'ti99', 'trs80': 'trs80', 'bandai-wswan': 'wonderswan', 'bandai-wswanc': 'wonderswancolor',
    'zmachine': 'zmachine', 'atari-jaguarcd': 'atarijaguarcd', 'entex-advision': 'adventurevision', 'pcw': 'amstradpcw',
    'sinclair-zxspectrum': 'zxspectrum', 'electron': 'electron',
}
# Requirement platforms named differently from the catalogue.
CATALOGUE_ID = {'colecoadam': 'adam'}


@lru_cache(maxsize=1)
def _bundled() -> dict[str, Any]:
    try:
        data = json.loads(_TABLE.read_text(encoding='utf-8'))
        if data.get('schema') == 'gamesourcehub-emulator-declared-systems-v1' and isinstance(data.get('profiles'), dict):
            return data
    except (OSError, ValueError):
        pass
    return {'profiles': {}, 'metadataRevision': None}


@lru_cache(maxsize=1024)
def system_platform(name: str) -> str | None:
    """Catalogue platform of one RetroBIOS console name, or ``None`` when no exact one."""
    from app.services.bios_metadata_sources import SYSTEMS
    from app.rom_catalog import platform_alias
    value = SYSTEMS.get(name) or EXACT.get(name)
    if not value:
        try:
            value = platform_alias(name)
        except Exception:
            value = None
    return CATALOGUE_ID.get(value, value) if value else None


def catalogue_platform(value: str) -> str:
    return CATALOGUE_ID.get(value, value)


def declared_systems(row: dict[str, Any]) -> tuple[list[str], str | None]:
    """Consoles a profile declares, and where the list comes from."""
    systems = row.get('systems')
    if isinstance(systems, list) and systems:
        return [s for s in systems if isinstance(s, str)][:64], 'collection'
    table = _bundled()
    bundled = table['profiles'].get(row.get('id'))
    if bundled:
        return list(bundled), 'bundled_retrobios_' + str(table.get('metadataRevision') or 'unknown')[:12]
    return [], None


def annotate(row: dict[str, Any]) -> dict[str, Any]:
    systems, provenance = declared_systems(row)
    mapped, unmapped = [], []
    for name in systems:
        platform = system_platform(name)
        if platform:
            if platform not in mapped:
                mapped.append(platform)
        elif name not in unmapped:
            unmapped.append(name)
    out = dict(row)
    out.pop('systems', None)
    out['declaredSystems'] = systems[:24]
    out['systemPlatforms'] = sorted(mapped)
    out['unmappedSystems'] = unmapped[:24]
    out['systemsProvenance'] = provenance
    return out


def platform_coverage(*, limit: int = 200, offset: int = 0) -> dict[str, Any]:
    """Every catalogue platform with the emulator profiles GameSourceHub knows for it."""
    from app.services import rom_discovery, rom_emulator_contracts
    from app.services import libretro_components, standalone_emulators
    facets = rom_discovery.facets(content_type='game', catalog_revision='')
    platforms = [(row.get('id'), row.get('label'), row.get('count')) for row in facets.get('items') or [] if row.get('id')]
    profiles = rom_emulator_contracts.coverage(limit=10_000)['items']
    with_requirements, declaring = {}, {}
    for row in profiles:
        for platform in row.get('platforms') or []:
            with_requirements.setdefault(catalogue_platform(platform), []).append(row['id'])
        for platform in row.get('systemPlatforms') or []:
            declaring.setdefault(platform, []).append(row['id'])
    cores, standalone = {}, {}
    for row in libretro_components.bundle()['items']:
        for platform in row.get('systems') or []:
            cores.setdefault(catalogue_platform(platform), []).append(row.get('coreId'))
    for row in standalone_emulators.bundle()['items']:
        for platform in row.get('systems') or []:
            standalone.setdefault(catalogue_platform(platform), []).append(row.get('emulatorId') or row.get('id'))
    items = []
    for pid, label, count in platforms:
        required = sorted(set(with_requirements.get(pid, [])))
        declared = sorted(set(declaring.get(pid, [])) | set(required))
        state = ('requirements_documented' if required else 'emulator_profile_known' if declared or cores.get(pid) or standalone.get(pid)
                 else 'no_known_profile')
        items.append({
            'platform': pid, 'label': label, 'gameCount': count, 'coverage': state,
            'emulatorProfiles': declared[:60], 'emulatorProfileCount': len(declared),
            'profilesWithRequirements': required[:60],
            'libretroComponents': sorted(set(cores.get(pid, []))), 'standaloneEmulators': sorted(set(standalone.get(pid, []))),
            'runtimeCompatibilityVerified': False,
            'limits': None if declared or cores.get(pid) or standalone.get(pid)
                      else 'no_emulator_profile_in_provider_sources_no_adapter_or_system_requirement_contract',
        })
    counts = {}
    for item in items:
        counts[item['coverage']] = counts.get(item['coverage'], 0) + 1
    limit = max(1, min(int(limit), 200)); offset = max(0, int(offset))
    table = _bundled()
    return {'schema': 'gamesourcehub-platform-coverage-v1', 'contractVersion': 1,
            'catalogRevision': facets.get('catalogRevision'), 'platformCount': len(items), 'coverageCounts': counts,
            'coverageMeaning': 'provider_metadata_not_installed_runtime_support',
            'coverageStates': {'requirements_documented': 'at_least_one_profile_documents_system_files',
                               'emulator_profile_known': 'known_emulator_without_documented_external_files',
                               'no_known_profile': 'no_emulator_profile_adapter_or_requirement_contract_in_provider_sources'},
            'declaredSystemsSource': {'metadataLicense': 'MIT', 'bundledRevision': table.get('metadataRevision'),
                                      'mapping': 'exact_names_only_categories_and_neighbour_models_not_mapped'},
            'items': items[offset:offset + limit], 'total': len(items), 'limit': limit, 'offset': offset,
            'nextOffset': offset + limit if offset + limit < len(items) else None}
