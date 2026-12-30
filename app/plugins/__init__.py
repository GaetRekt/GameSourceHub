"""Source registry (0.1.407).

GameSourceHub ships without any source: ``PLUGINS`` maps each source slug to its class
and is filled by the extensions found in ``data/sources`` (and ``GSH_SOURCES_DIR``), see
:mod:`app.source_packages`. The extensions are loaded on the first read of the registry,
once every module is imported, and the dict is updated in place when an extension is
installed or removed, so ``from app.plugins import PLUGINS`` stays current.

This package also holds the SDK the extensions build on: ``base`` (SourcePlugin,
FieldSpec), ``community_base`` (bounded HTML readers), ``community_cookies``,
``_detail_scan`` and ``sdk`` (shared helpers, ClickResolver).
"""


class SourceRegistry(dict):
    """Slug → source class, filled from the installed extensions on first use."""

    @staticmethod
    def _ensure():
        from app import source_packages
        source_packages.ensure_loaded()

    def __getitem__(self, key):
        self._ensure(); return super().__getitem__(key)

    def __contains__(self, key):
        self._ensure(); return super().__contains__(key)

    def __iter__(self):
        self._ensure(); return super().__iter__()

    def __len__(self):
        self._ensure(); return super().__len__()

    def __bool__(self):
        return len(self) > 0

    def get(self, key, default=None):
        self._ensure(); return super().get(key, default)

    def keys(self):
        self._ensure(); return super().keys()

    def values(self):
        self._ensure(); return super().values()

    def items(self):
        self._ensure(); return super().items()

    def copy(self):
        self._ensure(); return dict(super().items())

    def __repr__(self):
        self._ensure(); return f'SourceRegistry({super().__repr__()})'


PLUGINS = SourceRegistry()
