"""Pinned standalone emulator builds (0.1.332, ROMDeck GSH-ROM-20261117-75).

Some emulators are not on Flathub and publish only a floating « continuous » build. The
entries here pin one numbered upstream release: fixed URL, size and SHA-256 checked by
GameSourceHub. The payload is not hosted nor executed by GameSourceHub; the client
downloads it from the upstream release, checks size and SHA-256, and asks for consent.
"""
import copy
import hashlib
import json
from functools import lru_cache
from pathlib import Path

from app.services.provider_certification import certificate

BUNDLE = Path(__file__).with_name('standalone_emulators.json')
_HOSTS = ['github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com']


@lru_cache(maxsize=1)
def bundle():
    return json.loads(BUNDLE.read_text())


def revision():
    return hashlib.sha256(json.dumps(bundle(), sort_keys=True).encode()).hexdigest()[:24]


def identity(row):
    return 'emulator:' + row['emulatorId'] + ':' + row['architecture'] + ':' + row['buildTag']


def _public(row):
    row = copy.deepcopy(row)
    return {**row, 'id': identity(row), 'contractVersion': 1, 'revision': revision(),
            'contentType': 'emulator_application', 'componentKind': 'standalone_emulator',
            'payloadHostedByGameSourceHub': False, 'startsDownload': False, 'startsInstallation': False,
            'artifact': {'url': row['url'], 'sizeBytes': row['sizeBytes'], 'sha256': row['sha256'],
                         'representation': row['format'],
                         'redirectPolicy': {'allowedHosts': list(_HOSTS), 'httpsOnly': True, 'forwardCredentials': False}},
            'clientChecksRequired': ['size_sha256', 'elf_architecture', 'explicit_consent'],
            'downloadConsentRequired': True, 'installConsentRequired': True}


def catalog(system='', architecture=''):
    rows = [r for r in bundle()['items'] if (not system or system in r['systems'])
            and (not architecture or architecture == r['architecture'])]
    return {**certificate(), 'schema': 'gamesourcehub-standalone-emulators-v1', 'contractVersion': 1,
            'catalogRevision': revision(), 'items': [_public(r) for r in rows], 'total': len(rows),
            'meaning': 'pinned_upstream_build_not_runtime_certification'}


def pointers(platform):
    """0.1.334 (ROMDeck GSH-ROM-75 follow-up): where a client already looks (system assets of
    a console), point to the pinned standalone builds for that console."""
    if not platform:
        return []
    return [{'id': identity(r), 'emulatorId': r['emulatorId'], 'name': r['name'], 'buildTag': r['buildTag'],
             'architecture': r['architecture'], 'sha256': r['sha256'], 'sizeBytes': r['sizeBytes'],
             'catalogPath': '/api/rom-discovery/standalone-emulators?system=' + platform}
            for r in bundle()['items'] if platform in r['systems']]
