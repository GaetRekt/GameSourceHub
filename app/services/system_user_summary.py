"""0.1.314 (ROMDeck GSH-ROM-20261116-57): short French summary for system references.

`note` keeps the technical upstream text (often English, sometimes source-code
references). `userSummary` is built only from structured fields already published,
so it never claims more than the reference itself: no verification, no compatibility.
"""
import re

CONTRACT_VERSION = 1
_KINDS = {'bios': 'BIOS', 'firmware': 'Firmware', 'support_files': 'Fichier de support',
          'decryption_keys': 'Clés de déchiffrement', 'utility': 'Utilitaire'}
_FRENCH = re.compile(r"[éèêàùçœ]|\b(?:le|la|les|des|du|une|pour|avec|ne|pas|est)\b", re.I)


def _requirement(item):
    if item.get('alternativeGroup'):
        return 'un fichier au choix dans son groupe'
    if item.get('requiredBySource') is True or item.get('required') is True:
        return 'obligatoire'
    if item.get('hleFallback'):
        return "facultatif, l'émulateur sait s'en passer"
    if item.get('optional') is True or item.get('required') is False:
        return 'facultatif'
    return 'selon la région et la version'


def summary(item):
    kind = _KINDS.get(item.get('contentType'), 'Fichier système')
    parts = [kind + ' ' + str(item.get('platformLabel') or item.get('platform') or '').strip()]
    emulator = item.get('emulatorDisplayName') or item.get('emulator')
    if emulator:
        parts[0] += ' pour ' + str(emulator)
    parts.append(_requirement(item))
    regions = [str(r) for r in item.get('regions') or [] if r][:3]
    if regions:
        parts.append('région ' + ', '.join(regions))
    if item.get('fileHashes'):
        parts.append('empreinte attendue publiée')
    if item.get('hasAcquisitionCandidates'):
        parts.append('source de téléchargement disponible')
    elif item.get('acquisition') == 'user_import' or item.get('upstreamAcquisition') == 'user_import':
        parts.append('à importer vous-même')
    return ' · '.join(p for p in parts if p).strip()


def decorate(item):
    """Add the summary to a public copy; the original note is left untouched."""
    item['userSummary'] = summary(item)
    item['userSummaryLanguage'] = 'fr'
    item['userSummaryContractVersion'] = CONTRACT_VERSION
    note = item.get('note')
    if isinstance(note, str) and note.strip():
        item['noteLanguage'] = 'fr' if _FRENCH.search(note) else 'en'
        item['noteAudience'] = 'technical'
    return item
