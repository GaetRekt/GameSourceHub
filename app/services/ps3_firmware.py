"""Official PlayStation 3 system software for RPCS3 (0.1.375, ROMDeck GSH-ROM-20261125-95).

Sony publishes the PS3 system software for free on its update servers. The update lists
(``ps3-updatelist.txt``) name one ``PS3UPDAT.PUP`` per region; on 25 November 2026 the US,
EU and JP lists all announce 4.93 and the three files are the same bytes (same size, same
MD5, which is also the name of Sony's image directory).

Sony serves these files over plain HTTP only. They are accepted only here, for these exact
URLs, and always with the pinned SHA-256: the client must verify the bytes before handing
them to ``rpcs3 --installfw``. GameSourceHub never downloads or serves the file itself.
"""
from __future__ import annotations

import copy
from pathlib import PurePosixPath
from urllib.parse import urlsplit

SOURCE_ID = 'sony-ps3-update'
VERSION = '4.93'
SIZE_BYTES = 206197916
SHA256 = '158471fd834f8ea8036136b6aab43cd86c7ba73d79ca30e0af3c0fe0001cf365'
MD5 = 'a2b60b6ac1d2e49e230144345616927c'
IMAGE_DIRECTORY = '2026_0318_a2b60b6ac1d2e49e230144345616927c'
CHECKED_AT = '2026-11-25'
# region → (image host, update-list host)
REGIONS = {'us': ('dus01', 'fus01'), 'eu': ('deu01', 'feu01'), 'jp': ('djp01', 'fjp01')}
HOSTS = tuple(f'{image}.ps3.update.playstation.net' for image, _ in REGIONS.values())


def url(region: str) -> str:
    image, _ = REGIONS[region]
    return f'http://{image}.ps3.update.playstation.net/update/ps3/image/{region}/{IMAGE_DIRECTORY}/PS3UPDAT.PUP'


def list_url(region: str) -> str:
    _, listing = REGIONS[region]
    return f'http://{listing}.ps3.update.playstation.net/update/ps3/list/{region}/ps3-updatelist.txt'


def allowed(candidate_url: str) -> bool:
    """Only the three pinned official URLs, nothing derived from them."""
    try:
        p = urlsplit(candidate_url)
    except ValueError:
        return False
    if p.username is not None or p.password is not None or p.query or p.fragment or p.port not in (None, 80):
        return False
    return candidate_url in {url(r) for r in REGIONS}


def applies(item: dict) -> bool:
    return (item.get('platform') == 'ps3' and item.get('contentType') == 'firmware'
            and PurePosixPath(str(item.get('expectedPath') or '')).name == 'PS3UPDAT.PUP')


def hashes() -> list[dict]:
    return [{'algorithm': 'sha256', 'value': SHA256, 'scope': 'file', 'provenance': 'official_sony_update_server_bytes', 'verified': False},
            {'algorithm': 'md5', 'value': MD5, 'scope': 'file', 'provenance': 'official_sony_update_server_bytes', 'verified': False}]


def annotate(item: dict) -> dict:
    """Give the RPCS3 firmware requirement the facts of the current official file."""
    if not applies(item):
        return item
    if not item.get('fileHashes'):
        item['fileHashes'] = hashes()
        item['hashDatabaseMatched'] = True
    item.setdefault('sizeBytes', None)
    if not item.get('sizeBytes'):
        item['sizeBytes'] = SIZE_BYTES
        item['sizeProvenance'] = 'official_sony_update_server_bytes'
    if not item.get('version'):
        item['version'] = VERSION
    item['officialSource'] = {
        'sourceId': SOURCE_ID, 'publisher': 'Sony Interactive Entertainment', 'systemSoftwareVersion': VERSION,
        'updateLists': {r: list_url(r) for r in REGIONS}, 'regionsIdentical': True, 'checkedAt': CHECKED_AT,
        'fileFormat': 'SCEUF', 'transport': 'http', 'httpsAvailable': False,
        'integrity': 'sha256_pinned_client_must_verify', 'installCommand': 'rpcs3 --installfw <file>',
        'note': 'Sony serves this file over HTTP only; verify the SHA-256 before installing. A newer version '
                'announced by the update list is not accepted until GameSourceHub pins it.'}
    return item


def candidates(item: dict, item_hashes: list[dict]) -> list[dict]:
    if not applies(item):
        return []
    if not any(h['algorithm'] == 'sha256' and h['value'] == SHA256 for h in item_hashes):
        return []
    rows = []
    for region in REGIONS:
        rows.append({'id': f'sysfile:sony-ps3-{VERSION}-{region}', 'sourceId': SOURCE_ID, 'platform': 'ps3',
                     'url': url(region), 'filename': 'PS3UPDAT.PUP', 'path': f'{region}/{IMAGE_DIRECTORY}/PS3UPDAT.PUP',
                     'sizeBytes': SIZE_BYTES, 'sizeProvenance': 'official_sony_update_server_bytes',
                     'representation': 'raw_file', 'version': VERSION, 'region': region,
                     'expectedFileHashes': copy.deepcopy([h for h in item_hashes if h['scope'] == 'file']),
                     'payloadHashScope': 'file', 'expectedPath': item['expectedPath'], 'verified': False,
                     'requirementSourceId': item.get('sourceId'), 'transport': 'http',
                     'integrity': 'sha256_pinned_client_must_verify', 'regionsIdentical': True,
                     'installFileName': 'PS3UPDAT.PUP'})
    return rows
