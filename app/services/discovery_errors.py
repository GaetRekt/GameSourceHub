"""Distinguish invalid published data from invalid caller parameters."""


class DiscoveryIndexError(ValueError):
    """A derived snapshot could not be built from its published catalogue."""


class SelectionContextMismatch(ValueError):
    """The caller must refresh its exact game/release context, never guess an alias."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def check_catalog_revision(expected, snapshot):
    import re
    if expected and not re.fullmatch(r'[a-f0-9]{24}', expected):
        raise ValueError('catalog_revision invalide')
    # Shared by PC and ROM selection routes: rebuilding is temporary even when
    # the caller supplies the served revision. Never turn it into a bad selection.
    # 0.1.436: a snapshot stale only because of the IGDB cache still serves its own revision.
    if expected and snapshot and snapshot.get('stale') and snapshot.get('staleReason') != 'execution':
        raise RuntimeError('catalog_index_preparing')
    if expected and (not snapshot or snapshot.get('catalogRevision') != expected):
        raise SelectionContextMismatch('catalog_revision_mismatch')
