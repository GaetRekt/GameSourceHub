"""Source extensions (0.1.407).

GameSourceHub ships without any source. Each source is an *extension*: a folder holding a
``manifest.json`` and a Python package ``plugin/`` whose ``__init__.py`` lists the source
classes it provides. Extensions live in ``data/sources/<id>/`` and are loaded when the
server starts; they can be exported as a ``.gshsource`` file and imported on another
installation. ``docs/SOURCES.md`` explains how to write one.

Layout of an extension::

    <id>/
      manifest.json        format, id, name, version, python, sources, requires
      plugin/__init__.py   SOURCES = [MySource, ...]; optional HOOKS and ROUTERS
      plugin/*.py          the rest of the code
      README.md, tests/…   optional, kept as is

The Python package is imported as ``gsh_sources.<python>``, so its modules can use
relative imports. An extension runs with the server's rights: installing one is installing
code. Imports from the console therefore need an install token (``GSH_SOURCE_INSTALL_TOKEN``)
or a console protected by ``GSH_AUTH_TOKEN``; ``python -m app.source_packages`` installs from
the command line on the server.

``GSH_SOURCES_DIR`` (paths separated by ``:``) adds read-only folders of extensions, for
development and tests; an extension installed in ``data/sources`` wins over one of the same
id found there.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import types
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from app import __version__
from app.paths import state_root
from app.plugins import PLUGINS
from app.plugins.base import SourcePlugin
from app.plugins.sdk import SDK_VERSION, ClickResolver

FORMAT = 'gamesourcehub-source-package'
BUNDLE_FORMAT = 'gamesourcehub-source-bundle'
FORMAT_VERSION = 1
SUFFIX = '.gshsource'
NAMESPACE = 'gsh_sources'
HOOK_NAMES = ('click_resolvers', 'source_file_page')
KINDS = ('source', 'library')

MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_UNPACKED_BYTES = 256 * 1024 * 1024
MAX_FILES = 5000

_ID = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$')
_PY = re.compile(r'^[a-z_][a-z0-9_]{0,62}$')
_VERSION = re.compile(r'^\d{1,6}\.\d{1,6}\.\d{1,6}(?:[-+][0-9A-Za-z.-]{1,40})?$')
_SKIP_PARTS = {'__pycache__', '.pytest_cache', '.git'}

_LOCK = threading.RLock()
PACKAGES: dict[str, dict[str, Any]] = {}
_HOOKS: dict[str, list[tuple[str, Any]]] = {}
_ROUTES: dict[str, list[Any]] = {}
_APP = None
_LOADED = False


class PackageError(ValueError):
    """Refusal with an HTTP status and a stable code for the API."""

    def __init__(self, code: str, message: str, status: int = 422):
        super().__init__(message)
        self.code = code
        self.status = status


# Locations -------------------------------------------------------------------------------

def installed_root() -> Path:
    return state_root() / 'data' / 'sources'


def dev_roots() -> list[Path]:
    raw = os.getenv('GSH_SOURCES_DIR') or ''
    return [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()]


def _package_dirs(root: Path) -> list[Path]:
    try:
        return sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith('.') and (p / 'manifest.json').is_file())
    except OSError:
        return []


# Manifest --------------------------------------------------------------------------------

def _version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r'\d+', value.split('-')[0].split('+')[0])[:3])


def validate_manifest(data: Any) -> dict[str, Any]:
    """Checked copy of a manifest; :class:`PackageError` explains the first problem."""
    if not isinstance(data, dict):
        raise PackageError('invalid_manifest', 'manifest.json : objet JSON attendu')
    if data.get('format') != FORMAT or data.get('formatVersion') != FORMAT_VERSION:
        raise PackageError('unsupported_format', f'manifest.json : format {FORMAT} version {FORMAT_VERSION} attendu')
    out: dict[str, Any] = {'format': FORMAT, 'formatVersion': FORMAT_VERSION}
    pkg = data.get('id')
    if not isinstance(pkg, str) or not _ID.fullmatch(pkg):
        raise PackageError('invalid_id', 'manifest.json : id en minuscules, chiffres et tirets (1 à 64 caractères)')
    out['id'] = pkg
    for key, limit in (('name', 80), ('description', 1000), ('author', 200), ('license', 80), ('homepage', 500)):
        value = data.get(key)
        if value is None and key != 'name':
            continue
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise PackageError('invalid_manifest', f'manifest.json : {key} texte de 1 à {limit} caractères')
        out[key] = value.strip()
    version = data.get('version')
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise PackageError('invalid_version', 'manifest.json : version au format 1.2.3')
    out['version'] = version
    python = data.get('python')
    if not isinstance(python, str) or not _PY.fullmatch(python):
        raise PackageError('invalid_manifest', 'manifest.json : python = nom de module Python (minuscules, chiffres, _)')
    out['python'] = python
    kind = data.get('kind', 'source')
    if kind not in KINDS:
        raise PackageError('invalid_manifest', 'manifest.json : kind = source ou library')
    out['kind'] = kind
    sources = data.get('sources', [] if kind == 'library' else None)
    low = 0 if kind == 'library' else 1
    high = 0 if kind == 'library' else 64
    if (not isinstance(sources, list) or not low <= len(sources) <= high
            or not all(isinstance(s, str) and _ID.fullmatch(s) for s in sources) or len(set(sources)) != len(sources)):
        raise PackageError('invalid_manifest', 'manifest.json : sources = liste de 1 à 64 identifiants distincts'
                           if kind == 'source' else 'manifest.json : une bibliothèque ne fournit aucune source')
    out['sources'] = list(sources)
    requires = data.get('requires') or {}
    if not isinstance(requires, dict):
        raise PackageError('invalid_manifest', 'manifest.json : requires doit être un objet')
    sdk = requires.get('sdk', SDK_VERSION)
    if sdk != SDK_VERSION:
        raise PackageError('incompatible_sdk', f'Extension écrite pour le SDK {sdk}, ce serveur fournit le SDK {SDK_VERSION}', 409)
    minimum = requires.get('gamesourcehub')
    if minimum is not None:
        if not isinstance(minimum, str) or not re.fullmatch(r'>=\s*\d+\.\d+\.\d+', minimum):
            raise PackageError('invalid_manifest', 'manifest.json : requires.gamesourcehub au format « >=0.1.407 »')
        wanted = minimum.replace('>=', '').strip()
        if _version_tuple(__version__) < _version_tuple(wanted):
            raise PackageError('core_too_old', f'Extension pour GameSourceHub {wanted} ou plus récent (installé : {__version__})', 409)
    needed = requires.get('extensions', [])
    if (not isinstance(needed, list) or len(needed) > 16 or not all(isinstance(x, str) and _ID.fullmatch(x) for x in needed)
            or len(set(needed)) != len(needed) or pkg in needed):
        raise PackageError('invalid_manifest', 'manifest.json : requires.extensions = liste d’identifiants d’extensions')
    out['requires'] = {'sdk': SDK_VERSION, **({'gamesourcehub': minimum} if minimum else {}), **({'extensions': list(needed)} if needed else {})}
    return out


def read_manifest(root: Path) -> dict[str, Any]:
    try:
        data = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise PackageError('invalid_manifest', f'manifest.json illisible : {type(exc).__name__}') from exc
    return validate_manifest(data)


def digest(root: Path) -> str:
    """SHA-256 of the extension's files (paths and bytes), caches excluded."""
    files = {path.relative_to(root).as_posix(): path for path in _files(root)}
    files.pop('settings.json', None)
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(rel.encode() + b'\0')
        h.update(hashlib.sha256(files[rel].read_bytes()).digest())
    return h.hexdigest()


def _files(root: Path):
    for path in root.rglob('*'):
        rel = path.relative_to(root)
        if any(part in _SKIP_PARTS for part in rel.parts) or path.suffix in {'.pyc', '.pyo'}:
            continue
        if path.is_file() and not path.is_symlink():
            yield path


# Loading ---------------------------------------------------------------------------------

def _namespace():
    module = sys.modules.get(NAMESPACE)
    if module is None:
        module = types.ModuleType(NAMESPACE)
        module.__path__ = []
        module.__package__ = NAMESPACE
        sys.modules[NAMESPACE] = module
    return module


def _drop_modules(python: str) -> None:
    name = f'{NAMESPACE}.{python}'
    for key in [k for k in sys.modules if k == name or k.startswith(name + '.')]:
        sys.modules.pop(key, None)
    ns = sys.modules.get(NAMESPACE)
    if ns is not None and hasattr(ns, python):
        try:
            delattr(ns, python)
        except AttributeError:
            pass
    importlib.invalidate_caches()


def _import(manifest: dict[str, Any], root: Path):
    package_dir = root / 'plugin'
    init = package_dir / '__init__.py'
    if not init.is_file():
        raise PackageError('invalid_package', 'plugin/__init__.py absent')
    ns = _namespace()
    name = f'{NAMESPACE}.{manifest["python"]}'
    _drop_modules(manifest['python'])
    spec = importlib.util.spec_from_file_location(name, init, submodule_search_locations=[str(package_dir)])
    if spec is None or spec.loader is None:
        raise PackageError('invalid_package', 'plugin/__init__.py ne peut pas être chargé')
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        _drop_modules(manifest['python'])
        raise
    setattr(ns, manifest['python'], module)
    return module


def _declared(module, manifest: dict[str, Any]) -> tuple[list[type], dict[str, list[Any]], list[Any]]:
    sources = list(getattr(module, 'SOURCES', None) or [])
    if manifest.get('kind') == 'library':
        if sources or getattr(module, 'HOOKS', None) or getattr(module, 'ROUTERS', None):
            raise PackageError('invalid_package', 'Une bibliothèque ne déclare ni SOURCES, ni HOOKS, ni ROUTERS : les extensions qui l’utilisent le font')
        return [], {}, []
    if not sources:
        raise PackageError('invalid_package', 'plugin/__init__.py doit définir SOURCES = [classe, …]')
    for cls in sources:
        if not (isinstance(cls, type) and issubclass(cls, SourcePlugin)) or cls is SourcePlugin:
            raise PackageError('invalid_package', 'SOURCES ne doit contenir que des classes dérivées de SourcePlugin')
    slugs = [cls.slug for cls in sources]
    if sorted(slugs) != sorted(manifest['sources']):
        raise PackageError('invalid_package', 'Les sources de SOURCES ne correspondent pas à manifest.json : '
                           + ', '.join(sorted(set(slugs) ^ set(manifest['sources']))))
    raw_hooks = getattr(module, 'HOOKS', None) or {}
    if not isinstance(raw_hooks, dict) or set(raw_hooks) - set(HOOK_NAMES):
        raise PackageError('invalid_package', 'HOOKS accepte seulement : ' + ', '.join(HOOK_NAMES))
    hooks: dict[str, list[Any]] = {}
    for name, values in raw_hooks.items():
        values = list(values or [])
        if name == 'click_resolvers' and not all(isinstance(v, ClickResolver) for v in values):
            raise PackageError('invalid_package', 'HOOKS["click_resolvers"] attend des ClickResolver')
        if name != 'click_resolvers' and not all(callable(v) for v in values):
            raise PackageError('invalid_package', f'HOOKS["{name}"] attend des fonctions')
        hooks[name] = values
    routers = list(getattr(module, 'ROUTERS', None) or [])
    return sources, hooks, routers


def _mount(pkg: str, routers: list[Any]) -> None:
    if _APP is None or not routers:
        return
    before = list(_APP.router.routes)
    for router in routers:
        _APP.include_router(router)
    added = [r for r in _APP.router.routes if not any(r is b for b in before)]
    _ROUTES[pkg] = added


def _unmount(pkg: str) -> None:
    routes = _ROUTES.pop(pkg, [])
    if _APP is not None and routes:
        _APP.router.routes[:] = [r for r in _APP.router.routes if not any(r is x for x in routes)]


def _load(root: Path, origin: str) -> dict[str, Any]:
    manifest = read_manifest(root)
    pkg = manifest['id']
    if root.name != pkg:
        raise PackageError('invalid_package', f'Le dossier « {root.name} » doit porter l’id du manifeste « {pkg} »')
    for other, info in PACKAGES.items():
        if other == pkg or info.get('status') != 'loaded':
            continue
        if info['python'] == manifest['python']:
            raise PackageError('python_conflict', f'Le module {manifest["python"]} est déjà fourni par {other}', 409)
        shared = set(info['sources']) & set(manifest['sources'])
        if shared:
            raise PackageError('source_conflict', f'Source(s) {", ".join(sorted(shared))} déjà fournie(s) par {other}', 409)
    missing = [d for d in manifest['requires'].get('extensions', []) if (PACKAGES.get(d) or {}).get('status') != 'loaded']
    if missing:
        raise PackageError('missing_dependency', 'Extension(s) requise(s) absente(s) ou en erreur : ' + ', '.join(missing), 409)
    module = _import(manifest, root)
    try:
        sources, hooks, routers = _declared(module, manifest)
    except Exception:
        _drop_modules(manifest['python'])
        raise
    for cls in sources:
        cls.package_id = pkg
        PLUGINS[cls.slug] = cls
    for name, values in hooks.items():
        _HOOKS.setdefault(name, []).extend((pkg, v) for v in values)
    _mount(pkg, routers)
    info = {**{k: manifest.get(k) for k in ('id', 'kind', 'name', 'version', 'description', 'author', 'license', 'homepage', 'python', 'sources', 'requires')},
            'origin': origin, 'path': str(root), 'status': 'loaded', 'error': None,
            'loadedAt': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'digest': digest(root)}
    PACKAGES[pkg] = info
    return info


def _unload(pkg: str) -> None:
    info = PACKAGES.pop(pkg, None)
    if not info:
        return
    for slug in info.get('sources') or []:
        cls = PLUGINS.get(slug)
        if cls is not None and getattr(cls, 'package_id', None) == pkg:
            PLUGINS.pop(slug, None)
    for name in list(_HOOKS):
        _HOOKS[name] = [(p, v) for p, v in _HOOKS[name] if p != pkg]
    _unmount(pkg)
    if info.get('python'):
        _drop_modules(info['python'])


def _record_error(root: Path, origin: str, exc: Exception) -> None:
    try:
        pkg = read_manifest(root)['id']
    except Exception:
        pkg = root.name
    if pkg in PACKAGES and PACKAGES[pkg].get('status') == 'loaded':
        return
    PACKAGES[pkg] = {'id': pkg, 'name': pkg, 'version': None, 'python': None, 'sources': [], 'origin': origin,
                     'path': str(root), 'status': 'error', 'error': f'{type(exc).__name__}: {exc}'[:500],
                     'loadedAt': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'digest': None}


def load_all(*, force: bool = False) -> dict[str, Any]:
    """Load installed extensions, then development folders; a broken one is reported, not fatal."""
    global _LOADED
    with _LOCK:
        if _LOADED and not force:
            return summary()
        _LOADED = True
        roots = [(installed_root(), 'installed')] + [(p, 'dev') for p in dev_roots()]
        candidates = []
        for base, origin in roots:
            for root in _package_dirs(base):
                current = PACKAGES.get(root.name)
                if (current and current.get('status') == 'loaded') or any(c[0].name == root.name for c in candidates):
                    continue
                candidates.append((root, origin))
        _load_in_order(candidates)
        return summary()


def _requirements(root: Path) -> list[str]:
    try:
        return read_manifest(root)['requires'].get('extensions', [])
    except Exception:
        return []


def _load_in_order(candidates: list[tuple[Path, str]]) -> list[str]:
    """Load extensions once what they require is loaded; the others are reported."""
    pending = list(candidates)
    loaded = []
    while pending:
        ready = [c for c in pending if all((PACKAGES.get(d) or {}).get('status') == 'loaded' for d in _requirements(c[0]))]
        if not ready:
            break
        for root, origin in ready:
            pending.remove((root, origin))
            try:
                _load(root, origin)
                loaded.append(root.name)
            except Exception as exc:  # A broken extension must never stop the server.
                _record_error(root, origin, exc)
    for root, origin in pending:
        missing = [d for d in _requirements(root) if (PACKAGES.get(d) or {}).get('status') != 'loaded']
        _record_error(root, origin, PackageError('missing_dependency', 'Extension(s) requise(s) absente(s) ou en erreur : ' + ', '.join(missing)))
    return loaded


def dependents(pkg: str) -> list[str]:
    """Loaded extensions that require ``pkg``, directly or through another one."""
    out: list[str] = []
    queue = [pkg]
    while queue:
        current = queue.pop()
        for other, info in PACKAGES.items():
            if other not in out and info.get('status') == 'loaded' and current in (info.get('requires') or {}).get('extensions', []):
                out.append(other)
                queue.append(other)
    return out


def ensure_loaded() -> None:
    """Load the extensions once (first read of ``PLUGINS``)."""
    if not _LOADED:
        load_all()


def reload_installed() -> dict[str, Any]:
    """Follow ``data/sources``: unload removed extensions, reload changed ones, load new ones.

    An extension whose scan is running is left as it is until the next reload. Reloading a
    library reloads the extensions that use it (their classes come from it).
    """
    with _LOCK:
        disk = {root.name: root for root in _package_dirs(installed_root())}
        removed, changed, skipped = [], [], []
        for pkg, info in list(PACKAGES.items()):
            if info.get('origin') != 'installed':
                continue
            if pkg not in disk:
                if info.get('status') == 'loaded' and running_sources(info.get('sources') or []):
                    skipped.append(pkg)
                    continue
                removed.append(pkg)
            elif info.get('status') == 'loaded' and info.get('digest') != digest(disk[pkg]):
                changed.append(pkg)
        stale = list(dict.fromkeys(removed + changed + [d for p in removed + changed for d in dependents(p)]))
        busy = [p for p in stale if running_sources((PACKAGES.get(p) or {}).get('sources') or [])]
        if busy:
            skipped.extend(p for p in busy if p not in skipped)
            stale = [p for p in stale if p not in busy and not any(b in dependents(p) for b in busy)]
        for pkg in reversed(stale):
            _unload(pkg)
        for pkg in [p for p, info in list(PACKAGES.items()) if info.get('status') == 'error' and info.get('origin') == 'installed']:
            PACKAGES.pop(pkg, None)
        before = {p for p, info in PACKAGES.items() if info.get('status') == 'loaded'}
        candidates = [(root, 'installed') for name, root in disk.items() if (PACKAGES.get(name) or {}).get('status') != 'loaded']
        loaded = _load_in_order(candidates)
        added = [p for p in loaded if p not in stale and p not in before]
        return {'added': added, 'reloaded': [p for p in loaded if p in stale], 'removed': [p for p in removed if p not in PACKAGES],
                'skippedRunning': skipped, **summary()}


def attach_app(app) -> None:
    """Give the FastAPI app so extensions can add their routes."""
    global _APP
    with _LOCK:
        _APP = app
        ensure_loaded()
        for pkg in list(PACKAGES):
            info = PACKAGES[pkg]
            if info.get('status') != 'loaded' or pkg in _ROUTES:
                continue
            module = sys.modules.get(f'{NAMESPACE}.{info["python"]}')
            _mount(pkg, list(getattr(module, 'ROUTERS', None) or []))


# Lookups used by the core ----------------------------------------------------------------

def hooks(name: str) -> list[Any]:
    # 0.1.455: load the extensions first, like the source registry. The ROM snapshot and
    # export children (0.1.379, 0.1.445) run in a fresh interpreter that never read
    # ``PLUGINS``: without this, every ROMSFUN file kept its « [Redump] » bracket in its
    # title and became a separate game.
    ensure_loaded()
    return [value for _pkg, value in _HOOKS.get(name, [])]


def click_resolver(stage: str, mode: str, url: str) -> ClickResolver | None:
    for resolver in hooks('click_resolvers'):
        if resolver.stage == stage:
            try:
                if resolver.matches(mode, url):
                    return resolver
            except Exception:
                continue
    return None


def any_hook(name: str, *args) -> bool:
    for hook in hooks(name):
        try:
            if hook(*args):
                return True
        except Exception:
            continue
    return False


DISPLAY_NAME_KEY = 'display_name'


def clean_display_name(value) -> str:
    """A name chosen for a source in the console (80 characters, no control character)."""
    if not isinstance(value, str):
        return ''
    value = ' '.join(value.split())
    return value if 0 < len(value) <= 80 and not any(ord(c) < 32 for c in value) else ''


def display_name(slug: str) -> str:
    """The name shown for a source: the one chosen in the console, else the source's own."""
    from app import db
    chosen = clean_display_name(dict(db.get_source_config(slug).get('config') or {}).get(DISPLAY_NAME_KEY))
    return chosen or str(getattr(PLUGINS.get(slug), 'name', slug))


def effective_config(slug: str) -> dict[str, Any]:
    """Field defaults of the installed source, then its saved settings."""
    from app import db
    cls = PLUGINS.get(slug)
    config = {f.key: f.default for f in getattr(cls, 'fields', ()) if f.default is not None}
    config.update(dict(db.get_source_config(slug).get('config') or {}))
    return config


def create(slug: str, config: dict[str, Any], log: Callable[[str], None] = lambda _m: None):
    cls = PLUGINS.get(slug)
    if cls is None:
        raise LookupError(f'Source {slug} non installée')
    return cls(config, log)


def package_of(slug: str) -> dict[str, Any] | None:
    cls = PLUGINS.get(slug)
    info = PACKAGES.get(getattr(cls, 'package_id', '') or '')
    if not info:
        return None
    return {k: info.get(k) for k in ('id', 'name', 'version', 'origin')}


def running_sources(slugs) -> list[str]:
    from app.services import runner
    with runner._lock:
        return sorted(set(slugs) & set(runner._running))


def summary() -> dict[str, Any]:
    packages = []
    for pkg in sorted(PACKAGES):
        info = PACKAGES[pkg]
        packages.append({k: info.get(k) for k in ('id', 'kind', 'name', 'version', 'description', 'author', 'license', 'homepage',
                                                  'sources', 'requires', 'origin', 'status', 'error', 'loadedAt', 'digest')})
    return {'contractVersion': 1, 'sdkVersion': SDK_VERSION, 'packages': packages,
            'sources': len(PLUGINS), 'installTokenConfigured': bool(install_token())}


_I18N_WARNED: set[str] = set()


def translations(lang: str) -> dict[str, Any]:
    """Strings of the loaded extensions in ``lang`` (their ``i18n/<lang>.json``), merged.

    The console is written in French; an extension can ship the English of the text it shows
    (setting labels, help, description) as ``{"strings": {french: english}, "patterns":
    [[regex, replacement]]}``. A file that is too big or malformed is ignored.

    0.1.454: when two extensions translate the same French text, the first one (in package
    order) is kept; a later package never overwrites it. A file with top-level keys other
    than ``strings`` and ``patterns`` is read as usual and logged once.
    """
    out: dict[str, Any] = {'strings': {}, 'patterns': []}
    if not re.fullmatch(r'[a-z]{2}', lang or ''):
        return out
    for pkg in sorted(PACKAGES):
        info = PACKAGES[pkg]
        if info.get('status') != 'loaded':
            continue
        path = Path(info['path']) / 'i18n' / f'{lang}.json'
        try:
            if not path.is_file() or path.stat().st_size > 512 * 1024:
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            extra = sorted(str(k)[:40] for k in data if k not in ('strings', 'patterns'))
            if extra and str(path) not in _I18N_WARNED:
                _I18N_WARNED.add(str(path))
                from app.logging_utils import warn
                warn('extensions', f'{pkg} : i18n/{lang}.json contient des clés ignorées ({", ".join(extra[:10])}) ; '
                     'seules « strings » et « patterns » sont lues')
        strings = data.get('strings') if isinstance(data, dict) else None
        if isinstance(strings, dict):
            for k, v in strings.items():
                if (isinstance(k, str) and isinstance(v, str) and 0 < len(k) <= 4000 and len(v) <= 4000
                        and k not in out['strings']):
                    out['strings'][k] = v
        patterns = data.get('patterns') if isinstance(data, dict) else None
        if isinstance(patterns, list):
            out['patterns'].extend([p[0], p[1]] for p in patterns[:200]
                                   if isinstance(p, list) and len(p) == 2 and all(isinstance(x, str) and len(x) <= 1000 for x in p))
    return out


def install_token() -> str:
    return str(os.getenv('GSH_SOURCE_INSTALL_TOKEN') or '').strip()


# Export ----------------------------------------------------------------------------------

def _settings_for(slugs) -> dict[str, Any]:
    """Saved settings of these sources, secret fields left out."""
    from app import db
    stored = db.list_source_configs()
    out = {}
    for slug in slugs:
        if slug not in stored:
            continue
        cls = PLUGINS.get(slug)
        secret = {f.key for f in getattr(cls, 'fields', ()) if f.secret}
        row = stored[slug]
        config = {k: v for k, v in dict(row.get('config') or {}).items() if k not in secret}
        out[slug] = {'enabled': bool(row.get('enabled', True)), 'config': config}
    return out


def _package_archive(pkg: str, *, settings: bool = True) -> tuple[str, bytes]:
    """One extension as a ``.gshsource`` file (code, and its sources' non-secret settings)."""
    info = PACKAGES.get(pkg)
    if not info or info.get('status') != 'loaded':
        raise PackageError('unknown_package', f'Extension {pkg} absente ou en erreur', 404)
    root = Path(info['path'])
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(_files(root)):
            rel = path.relative_to(root).as_posix()
            if rel == 'settings.json':
                continue
            zf.write(path, rel)
        if settings and info.get('sources'):
            zf.writestr('settings.json', json.dumps({'format': 'gamesourcehub-source-settings', 'formatVersion': 1,
                                                     'exportedAt': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                                                     'sources': _settings_for(info['sources'])}, ensure_ascii=False, indent=2))
    return f'{pkg}-{info["version"]}{SUFFIX}', buffer.getvalue()


def required_closure(pkgs) -> list[str]:
    """``pkgs`` and every extension they require, the required ones first."""
    ordered: list[str] = []

    def visit(pkg, trail):
        if pkg in ordered:
            return
        if pkg in trail:
            raise PackageError('dependency_cycle', 'Dépendances circulaires : ' + ' → '.join(trail + [pkg]))
        info = PACKAGES.get(pkg)
        if not info or info.get('status') != 'loaded':
            raise PackageError('unknown_package', f'Extension {pkg} absente ou en erreur', 404)
        for dep in (info.get('requires') or {}).get('extensions', []):
            visit(dep, trail + [pkg])
        ordered.append(pkg)
    for pkg in pkgs:
        visit(pkg, [])
    return ordered


def _bundle(pkgs: list[str], *, settings: bool) -> bytes:
    buffer = io.BytesIO()
    entries = []
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_STORED) as zf:
        for pkg in pkgs:
            name, data = _package_archive(pkg, settings=settings)
            zf.writestr(name, data)
            entries.append({'file': name, 'id': pkg, 'version': PACKAGES[pkg]['version'], 'kind': PACKAGES[pkg].get('kind', 'source'),
                            'sha256': hashlib.sha256(data).hexdigest()})
        zf.writestr('bundle.json', json.dumps({'format': BUNDLE_FORMAT, 'formatVersion': FORMAT_VERSION,
                                               'exportedAt': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                                               'gamesourcehub': __version__, 'packages': entries}, indent=2))
    return buffer.getvalue()


def export_package(pkg: str, *, settings: bool = True) -> tuple[str, bytes]:
    """One extension; with the libraries it requires when it has some (a small bundle)."""
    with _LOCK:
        needed = required_closure([pkg])
        if len(needed) == 1:
            return _package_archive(pkg, settings=settings)
        return f'{pkg}-{PACKAGES[pkg]["version"]}{SUFFIX}', _bundle(needed, settings=settings)


def export_selection(pkgs: list[str], *, settings: bool = True) -> tuple[str, bytes]:
    """Several chosen extensions in one file, with what they require."""
    with _LOCK:
        if not pkgs:
            raise PackageError('empty_selection', 'Aucune extension choisie', 422)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
        return f'gamesourcehub-sources-{len(pkgs)}-{stamp}.zip', _bundle(required_closure(pkgs), settings=settings)


def export_all(*, settings: bool = True) -> tuple[str, bytes]:
    with _LOCK:
        loaded = sorted(p for p, info in PACKAGES.items() if info.get('status') == 'loaded')
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
        return f'gamesourcehub-sources-{stamp}.zip', _bundle(required_closure(loaded), settings=settings)


# Import ----------------------------------------------------------------------------------

def _safe_name(name: str) -> str | None:
    if '\\' in name or name.startswith('/') or re.match(r'^[A-Za-z]:', name):
        return None
    parts = PurePosixPath(name).parts
    if not parts or any(p in {'..', '.'} or p.startswith('..') for p in parts):
        return None
    return '/'.join(parts)


def _read_zip(data: bytes) -> dict[str, bytes]:
    if len(data) > MAX_ARCHIVE_BYTES:
        raise PackageError('archive_too_large', f'Archive de plus de {MAX_ARCHIVE_BYTES // 2**20} Mio', 413)
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise PackageError('not_a_zip', 'Fichier ZIP attendu') from exc
    files: dict[str, bytes] = {}
    total = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES:
            raise PackageError('too_many_files', f'Plus de {MAX_FILES} fichiers')
        for info in infos:
            mode = (info.external_attr >> 16) & 0o170000
            if mode and mode not in (stat.S_IFREG, stat.S_IFDIR):
                raise PackageError('unsafe_archive', f'Entrée non ordinaire refusée : {info.filename[:120]}')
            if info.is_dir():
                continue
            name = _safe_name(info.filename)
            if name is None:
                raise PackageError('unsafe_archive', f'Chemin refusé : {info.filename[:120]}')
            total += info.file_size
            if total > MAX_UNPACKED_BYTES:
                raise PackageError('archive_too_large', f'Contenu de plus de {MAX_UNPACKED_BYTES // 2**20} Mio', 413)
            if name in files:
                raise PackageError('unsafe_archive', f'Entrée en double : {name[:120]}')
            files[name] = zf.read(info)
    return files


def _strip_top(files: dict[str, bytes]) -> dict[str, bytes]:
    """Accept a ZIP of the extension folder itself (one top folder holding manifest.json)."""
    if 'manifest.json' in files or 'bundle.json' in files:
        return files
    tops = {name.split('/', 1)[0] for name in files}
    if len(tops) == 1:
        top = tops.pop()
        if f'{top}/manifest.json' in files:
            return {name.split('/', 1)[1]: data for name, data in files.items() if '/' in name}
    return files


def read_archive(data: bytes) -> list[dict[str, Any]]:
    """Extensions inside a ``.gshsource`` file or an export of all sources."""
    files = _strip_top(_read_zip(data))
    if 'bundle.json' in files:
        try:
            bundle = json.loads(files['bundle.json'])
        except ValueError as exc:
            raise PackageError('invalid_bundle', 'bundle.json illisible') from exc
        if not isinstance(bundle, dict) or bundle.get('format') != BUNDLE_FORMAT:
            raise PackageError('invalid_bundle', f'bundle.json : format {BUNDLE_FORMAT} attendu')
        out = []
        for entry in bundle.get('packages') or []:
            name = entry.get('file') if isinstance(entry, dict) else None
            if not isinstance(name, str) or name not in files:
                raise PackageError('invalid_bundle', 'bundle.json cite un fichier absent')
            if entry.get('sha256') and hashlib.sha256(files[name]).hexdigest() != entry['sha256']:
                raise PackageError('invalid_bundle', f'Empreinte différente pour {name}')
            out.extend(read_archive(files[name]))
        if not out:
            raise PackageError('invalid_bundle', 'Aucune extension dans cet export')
        return out
    if 'manifest.json' not in files:
        raise PackageError('invalid_package', 'manifest.json absent à la racine de l’archive')
    try:
        manifest = validate_manifest(json.loads(files['manifest.json']))
    except ValueError as exc:
        if isinstance(exc, PackageError):
            raise
        raise PackageError('invalid_manifest', 'manifest.json illisible') from exc
    if 'plugin/__init__.py' not in files:
        raise PackageError('invalid_package', 'plugin/__init__.py absent')
    settings = None
    if 'settings.json' in files:
        try:
            raw = json.loads(files['settings.json'])
        except ValueError as exc:
            raise PackageError('invalid_settings', 'settings.json illisible') from exc
        settings = raw.get('sources') if isinstance(raw, dict) else None
        if not isinstance(settings, dict):
            raise PackageError('invalid_settings', 'settings.json : objet « sources » attendu')
    body = {k: v for k, v in files.items() if k != 'settings.json'}
    return [{'manifest': manifest, 'files': body, 'settings': settings,
             'size': sum(len(v) for v in body.values())}]


def _write(root: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _apply_settings(manifest: dict[str, Any], settings: dict[str, Any] | None, mode: str) -> list[str]:
    from app import db
    if not settings or mode == 'none':
        return []
    stored = db.list_source_configs()
    applied = []
    for slug in manifest['sources']:
        entry = settings.get(slug)
        cls = PLUGINS.get(slug)
        if not isinstance(entry, dict) or cls is None or (mode == 'missing' and slug in stored):
            continue
        incoming = dict(entry.get('config') or {})
        try:
            config = cls.validate_config_patch({k: v for k, v in incoming.items()
                                                if k in {f.key for f in cls.fields} and not
                                                any(f.key == k and f.secret for f in cls.fields)})
        except ValueError:
            continue
        name = clean_display_name(incoming.get(DISPLAY_NAME_KEY))
        if name:
            config[DISPLAY_NAME_KEY] = name
        current = dict(db.get_source_config(slug).get('config') or {}) if mode == 'all' else {}
        current.update(config)
        enabled = entry.get('enabled', True)
        db.set_source_config(slug, enabled if isinstance(enabled, bool) else True, current)
        applied.append(slug)
    return applied


def _files_digest(files: dict[str, bytes]) -> str:
    """Same digest as :func:`digest` for the files of an archive."""
    h = hashlib.sha256()
    for rel in sorted(files):
        if set(PurePosixPath(rel).parts) & _SKIP_PARTS or rel.endswith(('.pyc', '.pyo')):
            continue
        h.update(rel.encode() + b'\0')
        h.update(hashlib.sha256(files[rel]).digest())
    return h.hexdigest()


def _archive_order(entries: list[dict[str, Any]]) -> list[str]:
    by_id = {e['manifest']['id']: e for e in entries}
    ordered: list[str] = []

    def visit(pkg, trail):
        if pkg in ordered or pkg not in by_id:
            return
        if pkg in trail:
            raise PackageError('dependency_cycle', 'Dépendances circulaires : ' + ' → '.join(trail + [pkg]))
        for dep in by_id[pkg]['manifest']['requires'].get('extensions', []):
            visit(dep, trail + [pkg])
        ordered.append(pkg)
    for entry in entries:
        visit(entry['manifest']['id'], [])
    return ordered


def install(data: bytes, *, replace: bool = False, settings: str = 'missing') -> dict[str, Any]:
    """Install every extension found in ``data``, the required ones first.

    An extension already installed with the same files is left as it is (« unchanged »).
    One with other files is replaced only with ``replace``; without it, a library the
    archive only brings along for another extension keeps its installed version.
    Replacing a library reloads the extensions that use it.
    """
    if settings not in {'missing', 'all', 'none'}:
        raise PackageError('invalid_option', 'settings : missing, all ou none')
    entries = read_archive(data)
    by_id = {e['manifest']['id']: e for e in entries}
    if len(by_id) != len(entries):
        raise PackageError('invalid_bundle', 'Extension en double dans le fichier')
    brought = {d for e in entries for d in e['manifest']['requires'].get('extensions', [])}
    results = []
    with _LOCK:
        base = installed_root()
        base.mkdir(parents=True, exist_ok=True)
        for pkg in _archive_order(entries):
            entry = by_id[pkg]
            manifest = entry['manifest']
            for dep in manifest['requires'].get('extensions', []):
                if dep not in by_id and (PACKAGES.get(dep) or {}).get('status') != 'loaded':
                    raise PackageError('missing_dependency', f'{pkg} requiert l’extension {dep} : l’importer avec elle '
                                       f'(l’export d’une source inclut ses bibliothèques)', 409)
            current = PACKAGES.get(pkg)
            loaded = bool(current and current.get('status') == 'loaded')
            if loaded and current.get('origin') == 'dev':
                raise PackageError('dev_package', f'{pkg} est chargée depuis GSH_SOURCES_DIR : retirez-la de ce dossier d’abord', 409)
            target = base / pkg
            exists = target.exists()
            row = {'id': pkg, 'kind': manifest.get('kind', 'source'), 'version': manifest['version'], 'sources': manifest['sources']}
            if loaded and exists and current.get('digest') == _files_digest(entry['files']):
                results.append({**row, 'state': 'unchanged', 'replaced': False,
                                'settingsApplied': _apply_settings(manifest, entry.get('settings'), settings)})
                continue
            if exists and not replace:
                if pkg in brought and loaded:
                    results.append({**row, 'version': current.get('version'), 'state': 'kept_installed', 'replaced': False, 'settingsApplied': []})
                    continue
                raise PackageError('already_installed', f'{pkg} est déjà installée dans une autre version (cocher « remplacer »)', 409)
            users = dependents(pkg) if loaded else []
            busy = running_sources([s for p in [pkg] + users for s in (PACKAGES.get(p) or {}).get('sources') or []])
            if busy:
                raise PackageError('source_running', f'Un scan est en cours ({", ".join(busy)}) : réessaie quand il sera fini', 409)
            reload_after = [(Path(PACKAGES[u]['path']), PACKAGES[u]['origin']) for u in users]
            for user in reversed(users):
                _unload(user)
            staging = base / f'.staging-{pkg}-{uuid.uuid4().hex[:8]}'
            trash = base / f'.previous-{pkg}-{uuid.uuid4().hex[:8]}'
            _write(staging, entry['files'])
            _unload(pkg)
            if exists:
                target.rename(trash)
            staging.rename(target)
            try:
                info = _load(target, 'installed')
            except Exception as exc:
                PACKAGES.pop(pkg, None)
                shutil.rmtree(target, ignore_errors=True)
                if exists:
                    trash.rename(target)
                    if loaded:
                        try:
                            _load(target, 'installed')
                        except Exception as again:
                            _record_error(target, 'installed', again)
                _load_in_order(reload_after)
                if isinstance(exc, PackageError):
                    raise
                raise PackageError('load_failed', f'{pkg} ne se charge pas : {type(exc).__name__}: {exc}'[:500]) from exc
            shutil.rmtree(trash, ignore_errors=True)
            _load_in_order(reload_after)
            results.append({**row, 'version': info['version'], 'state': 'replaced' if exists else 'installed', 'replaced': exists,
                            'settingsApplied': _apply_settings(manifest, entry.get('settings'), settings)})
    return {'installed': results, **summary()}


def uninstall(pkg: str) -> dict[str, Any]:
    """Remove an installed extension's code; its settings and catalogue data stay."""
    with _LOCK:
        info = PACKAGES.get(pkg)
        target = installed_root() / pkg
        if not info or info.get('origin') != 'installed':
            raise PackageError('unknown_package', f'{pkg} n’est pas une extension installée', 404)
        users = dependents(pkg)
        if users:
            raise PackageError('required_by', f'{pkg} est utilisée par : {", ".join(users)} — les retirer d’abord', 409)
        if running_sources(info.get('sources') or []):
            raise PackageError('source_running', f'Un scan de {pkg} est en cours : réessaie quand il sera fini', 409)
        _unload(pkg)
        if target.exists():
            trash = installed_root() / f'.removed-{pkg}-{uuid.uuid4().hex[:8]}'
            target.rename(trash)
            shutil.rmtree(trash, ignore_errors=True)
        return {'removed': pkg, **summary()}


# Command line ----------------------------------------------------------------------------

def _cli(argv: list[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog='python -m app.source_packages', description='Extensions de sources GameSourceHub')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('list', help='extensions installées')
    p = sub.add_parser('export', help='exporter une ou plusieurs extensions (avec leurs bibliothèques)'); p.add_argument('id', nargs='+'); p.add_argument('--out', required=True)
    p.add_argument('--no-settings', action='store_true')
    p = sub.add_parser('export-all', help='exporter toutes les extensions'); p.add_argument('--out', required=True)
    p.add_argument('--no-settings', action='store_true')
    p = sub.add_parser('import', help='installer un fichier .gshsource ou un export complet'); p.add_argument('file')
    p.add_argument('--replace', action='store_true'); p.add_argument('--settings', choices=('missing', 'all', 'none'), default='missing')
    p = sub.add_parser('remove', help='désinstaller une extension'); p.add_argument('id')
    sub.add_parser('reload', help='(serveur en marche) rien : utiliser « Recharger les extensions » ou POST /api/source-packages/reload')
    args = parser.parse_args(argv)
    from app import db
    db.init_db()
    load_all()
    try:
        if args.command == 'list':
            result: Any = summary()
        elif args.command in {'export', 'export-all'}:
            if args.command == 'export':
                name, data = (export_package(args.id[0], settings=not args.no_settings) if len(args.id) == 1
                              else export_selection(args.id, settings=not args.no_settings))
            else:
                name, data = export_all(settings=not args.no_settings)
            out = Path(args.out)
            if out.is_dir():
                out = out / name
            out.write_bytes(data)
            result = {'file': str(out), 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
        elif args.command == 'import':
            result = install(Path(args.file).read_bytes(), replace=args.replace, settings=args.settings)
            result['note'] = 'Le serveur en marche charge les nouvelles extensions avec « Recharger » (page Sources) ou au redémarrage.'
        elif args.command == 'remove':
            result = uninstall(args.id)
        else:
            result = {'note': 'Ce processus est distinct du serveur : POST /api/source-packages/reload ou le bouton « Recharger les extensions ».'}
    except PackageError as exc:
        print(json.dumps({'error': exc.code, 'message': str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    # Run the module imported by the app (not this __main__ copy), which holds the loaded extensions.
    from app.source_packages import _cli as _package_cli
    raise SystemExit(_package_cli(sys.argv[1:]))
