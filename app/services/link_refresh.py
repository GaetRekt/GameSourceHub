"""Re-filter the public exports after a link change, without rebuilding the catalogue.

0.1.445. Until then, one link entering or leaving a hard exclusion made every public
export stale, and the automation answered with a full PC rebuild (identity passes, IGDB,
merge, every export: 1 to 3.4 h on the production VM) followed by a ROM rebuild. Yet the
link filter is only a projection applied at write time (``link_health.export_row``), and
the unfiltered projection is kept next to each public file:

* ``data/unified/catalog.json`` (durable catalogue) for ``exports/unified/catalog.json``;
* ``data/unified/hydra.json`` and ``hydra-enriched.json`` (written by every build since
  0.1.445) for the two unified Hydra lists;
* the source manifests for the per-source exports (rendered again one source at a time).

The compact index carries no download URL: only its mark is renewed after a check. ROM
exports have no unfiltered twin: when a ROM link actually changes, the ROM export is
rebuilt (in its child process), and only then.

Whenever a twin is missing, not in the canonical layout or older than its public file,
the caller falls back to the full rebuild (``rebuild`` in the result), as before.
"""
from __future__ import annotations

import gc
import json
from pathlib import Path
from typing import Any, Callable

# Job kind (``jobs.source_slug``) of the automation's refresh job: admission control and
# the console can tell it apart from a scan or a link recheck.
JOB_KIND = 'link-refresh'

CATALOG = 'exports/unified/catalog.json'
INDEX = 'exports/unified/catalog.index.json'
UNIFIED_TWINS = {'exports/unified/hydra.json': 'hydra.json',
                 'exports/unified/hydra-enriched.json': 'hydra-enriched.json'}
SOURCE_DIRS = ('manifest', 'hydra', 'hydra-enriched')
ADMIN_KEYS = ('catalogAdminOverridesApplied', 'catalogAdminOverridesUpdatedAt')
_BOUND = 32 * 1024 * 1024
_LINK_MARKERS = (b'"uris":', b'"artifacts":', b'"supplemental_artifacts":')


class NotRefreshable(Exception):
    """The export cannot be re-filtered from what is on disk: rebuild it."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# -- canonical export reader --------------------------------------------------------------

class _Canonical:
    """Header, rows and trailer of an export in the canonical layout.

    Canonical = what ``exporter._iter_indented_object`` and ``_render_export`` write: a
    ``{`` line, top-level keys indented by two spaces, and one compact row per line in the
    streamed array. The header is parsed up front; the trailer once the rows are read.
    """

    def __init__(self, path: Path, array_key: str):
        self.path = path
        self.fh = path.open('rb')
        self.trailer: dict[str, Any] | None = None
        try:
            self._open(array_key)
        except BaseException:
            self.fh.close()
            raise

    def _open(self, array_key: str) -> None:
        if self.fh.readline() != b'{\n':
            raise NotRefreshable('twin_layout')
        prefix = b'  ' + json.dumps(array_key).encode() + b': '
        head: list[bytes] = []
        size = 0
        while True:
            line = self.fh.readline()
            if not line:
                raise NotRefreshable('twin_layout')
            if line.startswith(prefix):
                break
            head.append(line)
            size += len(line)
            if size > _BOUND:
                raise NotRefreshable('twin_header_too_large')
        raw = b''.join(head).rstrip()
        if raw and not raw.endswith(b','):
            raise NotRefreshable('twin_layout')
        try:
            self.head = json.loads(b'{\n' + raw[:-1] + b'\n}') if raw else {}
        except ValueError:
            raise NotRefreshable('twin_layout') from None
        rest = line[len(prefix):]
        if rest == b'[\n':
            self._empty_tail = None
        elif rest.startswith(b'[]'):
            self._empty_tail = rest[2:]
        else:
            raise NotRefreshable('twin_layout')

    def rows(self):
        if self._empty_tail is not None:
            self._read_trailer(self._empty_tail)
            return
        while True:
            line = self.fh.readline()
            if line.startswith(b'    '):
                body = line[4:].rstrip(b'\n')
                if body.endswith(b','):
                    body = body[:-1]
                try:
                    yield json.loads(body)
                except ValueError:
                    raise NotRefreshable('twin_layout') from None
            elif line.startswith(b'  ]'):
                self._read_trailer(line[3:])
                return
            else:
                raise NotRefreshable('twin_layout')

    def _read_trailer(self, start: bytes) -> None:
        rest = start + self.fh.read(_BOUND + 1)
        if len(rest) > _BOUND:
            raise NotRefreshable('twin_trailer_too_large')
        try:
            value = json.loads(b'{"_":0' + rest)
        except ValueError:
            raise NotRefreshable('twin_layout') from None
        value.pop('_', None)
        self.trailer = value

    def close(self) -> None:
        self.fh.close()


def refilter_twin(twin: Path, public: Path, *, catalog: bool = False) -> bool:
    """Write ``public`` as the link filter of ``twin``; True when its bytes changed.

    Same bytes as the build's own writer for the same rows: the header and trailer values
    are rendered again by the same writer, and each row goes through ``export_row``.
    ``catalog``: the durable catalogue, whose public copy also carries the catalog-admin
    override counters (counted as the build counts them).
    """
    from app.services import exporter
    array_key = 'items' if catalog else 'downloads'
    reader = _Canonical(twin, array_key)
    applied = {'count': 0}
    overrides: dict[str, Any] = {}
    updated_at = None
    if catalog:
        overrides, updated_at = exporter._catalog_admin_overrides()
        from app.services.catalog_admin import _group_key

    def rows():
        for row in reader.rows():
            if overrides and isinstance(row, dict) and overrides.get(_group_key(row)):
                applied['count'] += 1
            yield row

    def fields():
        yield from reader.head.items()
        yield array_key, exporter._stream_array(rows())
        for key, value in (reader.trailer or {}).items():
            if catalog and key in ADMIN_KEYS:
                continue
            yield key, value
        if catalog and applied['count']:
            yield 'catalogAdminOverridesApplied', applied['count']
            yield 'catalogAdminOverridesUpdatedAt', updated_at

    try:
        changed = exporter._atomic_stream_json_object(public, fields())
    finally:
        reader.close()
    if reader.trailer is None:
        raise NotRefreshable('twin_layout')
    if not catalog:
        _note_lineage(public, twin)
    return changed


# -- lineage of the Hydra twins -----------------------------------------------------------

def _lineage_path() -> Path:
    from app.services import exporter
    return exporter.DURABLE_UNIFIED.parent / 'link-refresh.json'


def _lineage() -> dict[str, Any]:
    try:
        value = json.loads(_lineage_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _note_lineage(public: Path, twin: Path) -> None:
    from app.services import exporter, link_health
    lineage = _lineage()
    lineage[public.name] = {'twin': link_health._file_stamp(twin), 'public': link_health._file_stamp(public)}
    exporter._atomic_write_text(_lineage_path(), json.dumps(lineage, sort_keys=True))


def _twin_for(target: str) -> Path:
    """The unfiltered twin of a unified Hydra list, if it is the one its public file came from."""
    from app.services import exporter, link_health
    twin = exporter.DURABLE_UNIFIED.parent / UNIFIED_TWINS[target]
    public = exporter.ROOT / target
    known = _lineage().get(public.name) or {}
    stamp = link_health._file_stamp(twin)
    if stamp is None:
        raise NotRefreshable('twin_missing')
    if known.get('twin') != stamp or known.get('public') != link_health._file_stamp(public):
        raise NotRefreshable('twin_lineage')
    return twin


def _durable_catalog() -> Path:
    """The durable catalogue, if it belongs to the same build as the published index."""
    from app.services import exporter
    from app.services.catalog_audit import iter_catalog_items
    durable = exporter.DURABLE_UNIFIED
    index = exporter.ROOT / INDEX
    if not durable.is_file() or not index.is_file():
        raise NotRefreshable('twin_missing')
    try:
        header, _ = iter_catalog_items(durable)
        index_header, _ = iter_catalog_items(index)
    except (OSError, ValueError):
        raise NotRefreshable('twin_layout') from None
    if (header.get('schema') != 'gamesourcehub-manifest-v1' or not header.get('generatedAt')
            or header.get('generatedAt') != index_header.get('generatedAt')
            or header.get('sourceStats') != index_header.get('sourceStats')):
        raise NotRefreshable('twin_lineage')
    return durable


# -- compact index ------------------------------------------------------------------------

def _renew_index_mark(revision: str) -> None:
    """The compact index has no download URL: renew its mark after checking it."""
    from app.services import exporter, link_health
    path = exporter.ROOT / INDEX
    mark = link_health.export_mark(INDEX)
    stamp = link_health._export_stamp(INDEX)
    if stamp is None or mark.get('stamp') != stamp:
        raise NotRefreshable('index_changed')
    scope = link_health.ScopeCollector()
    with path.open('rb') as fh:
        for line in fh:
            if not any(marker in line for marker in _LINK_MARKERS):
                continue
            try:
                row = json.loads(line.strip().rstrip(b','))
            except ValueError:
                raise NotRefreshable('index_links') from None
            if link_health.export_row(row) != row:
                raise NotRefreshable('index_filtered')
            scope.add_row(row)
    if link_health._export_stamp(INDEX) != stamp:
        raise NotRefreshable('index_changed')
    link_health.mark_exports(revision, [INDEX], scopes={INDEX: scope})


# -- refresh ------------------------------------------------------------------------------

def watched_targets() -> list[str]:
    """Public exports a link change can make stale and that this module can refresh.

    Per-source exports are included only once validated (their mark matches the file):
    an unmarked one is left to the next build, as before.
    """
    from app.services import exporter, link_health
    from app.services.publish_workflow import DEFAULT_UNIFIED_FILES
    out = list(DEFAULT_UNIFIED_FILES) + [t for t in UNIFIED_TWINS if t not in DEFAULT_UNIFIED_FILES]
    for directory in SOURCE_DIRS:
        folder = exporter.EXPORTS / directory
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob('*.json')):
            target = f'exports/{directory}/{path.name}'
            mark = link_health.export_mark(target)
            if mark.get('stamp') is not None and mark.get('stamp') == link_health._export_stamp(target):
                out.append(target)
    return out


def stale_targets() -> list[str]:
    from app.services import link_health
    if link_health.revision() == '0':
        return []
    return link_health.stale_exports(watched_targets(), exact=True)


def refresh(*, wait: bool = False, log: Callable[[str], None] | None = None, stale: list[str] | None = None) -> dict[str, Any]:
    """Bring the stale public exports back in line with the link observations.

    Returns ``rebuild``: the domains (``pc``, ``rom``) that still need the full rebuild,
    with ``reasons``. ``deferred``: a unified build holds the lock (``wait=False``);
    ``retry``: the links changed meanwhile, try again.
    """
    from app.services import exporter
    stale = stale_targets() if stale is None else list(stale)
    result: dict[str, Any] = {'stale': len(stale), 'refiltered': [], 'unchanged': [], 'remarked': [],
                              'sources': [], 'rebuild': [], 'reasons': {}}
    if not stale:
        return result
    rom = [t for t in stale if t.startswith('exports/romdeck/')]
    pc = [t for t in stale if t not in rom]
    if pc:
        lock = exporter._unified_lock
        if not (lock.acquire(True, 6 * 3600) if wait else lock.acquire(False)):
            result['deferred'] = True
            return result
        try:
            _refresh_pc(pc, result, log)
        except NotRefreshable as exc:
            result['rebuild'].append('pc')
            result['reasons']['pc'] = exc.code
        except RuntimeError as exc:
            if str(exc) != 'links_changed_during_export_retry':
                result['rebuild'].append('pc')
                result['reasons']['pc'] = type(exc).__name__
            else:
                result['retry'] = True
        except Exception as exc:
            result['rebuild'].append('pc')
            result['reasons']['pc'] = type(exc).__name__
        finally:
            lock.release()
            gc.collect()
    if rom:
        # No unfiltered ROM twin: the ROM export is rebuilt, only when a ROM link changed.
        result['rebuild'].append('rom')
        result['reasons']['rom'] = 'rom_links_changed'
    return result


def _refresh_pc(stale: list[str], result: dict[str, Any], log) -> None:
    from app.services import exporter, link_health
    revision = link_health.revision()
    unified = [t for t in stale if t == CATALOG or t in UNIFIED_TWINS]
    sources = sorted({Path(t).stem for t in stale if t.split('/')[1] in SOURCE_DIRS and t.count('/') == 2})
    unknown = [t for t in stale if t not in unified and t != INDEX and not (t.split('/')[1] in SOURCE_DIRS and t.count('/') == 2)]
    if unknown:
        raise NotRefreshable('unknown_export')
    # Check every twin before writing anything.
    plan = [(t, _durable_catalog() if t == CATALOG else _twin_for(t)) for t in unified]
    catalog_changed = False
    with exporter._unified_generation_lock:
        for target, twin in plan:
            changed = refilter_twin(twin, exporter.ROOT / target, catalog=target == CATALOG)
            (result['refiltered'] if changed else result['unchanged']).append(target)
            catalog_changed = catalog_changed or (changed and target == CATALOG)
        if INDEX in stale:
            _renew_index_mark(revision)
            result['remarked'].append(INDEX)
    for slug in sources:
        if exporter.refresh_source_exports(slug):
            result['sources'].append(slug)
        gc.collect()
    if catalog_changed:
        _after_catalog_change(exporter.ROOT / CATALOG)
    if log:
        log(f"Liens : {len(result['refiltered']) + len(result['unchanged'])} export(s) filtré(s) de nouveau, "
            f"{len(result['sources'])} source(s) régénérée(s), sans reconstruction complète")


def _after_catalog_change(path: Path) -> None:
    """What a build does after rewriting the public catalogue."""
    try:
        from app.services import catalog_admin
        if path.with_name(path.name + '.sha256').is_file():
            catalog_admin._write_sha256(path)
        catalog_admin._invalidate_cache()
    except Exception as exc:
        print(f'[GameSourceHub] link refresh: catalog-admin bookkeeping {type(exc).__name__}', flush=True)
    try:
        from app.services import store_downloads
        store_downloads.prewarm_after_publication()
    except Exception:
        pass


def summary(result: dict[str, Any]) -> dict[str, Any]:
    """Counts only: no path that could carry a source's name in an automation job row."""
    return {'stale': result.get('stale', 0), 'refiltered': len(result.get('refiltered') or []),
            'unchanged': len(result.get('unchanged') or []), 'remarked': len(result.get('remarked') or []),
            'sources': len(result.get('sources') or []), 'rebuild': list(result.get('rebuild') or []),
            'reasons': dict(result.get('reasons') or {}), 'deferred': bool(result.get('deferred')),
            'retry': bool(result.get('retry'))}
