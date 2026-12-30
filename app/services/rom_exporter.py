from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from app.rom_catalog import RomCatalogItem, canonical_url, norm, parse_rom_variant, stable_id
from app.paths import state_root
from app.rom_metadata import normalize_game, category_row, CONTENT_TYPES

ROOT = state_root()
OUT = ROOT / "exports" / "romdeck"
SRC = OUT / "sources"
MANIFESTS = OUT / "manifests"
STATE = ROOT / "data" / "romdeck-source-manifests"


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


_ROW_FIELDS = ('items', 'downloads', 'games')


def _stream_export(f, payload, row_filter=None):
    """Same bytes as ``_render_export(export_document(payload))``, written row by row.

    0.1.322: rendering the whole ROM catalogue as one string (and filtering it as a full
    copy first) cost several hundred MiB at the end of every ROM scan.
    """
    from app.services.exporter import _render_export, _render_value
    if not (isinstance(payload, dict) and payload):
        f.write(_render_export(payload))
        return
    f.write("{\n  ")
    for position, (key, value) in enumerate(payload.items()):
        if position:
            f.write(",\n  ")
        f.write(json.dumps(str(key), ensure_ascii=False) + ": ")
        if key in _ROW_FIELDS and isinstance(value, list) and row_filter is not None:
            rows = (out for row in value if (out := row_filter(row)) is not None or row is None)
        elif isinstance(value, list) and value:
            rows = iter(value)
        else:
            f.write(_render_value(value))
            continue
        first = next(rows, _ROW_END)
        if first is _ROW_END:
            f.write(_render_value([]))
            continue
        f.write("[\n    " + json.dumps(first, ensure_ascii=False, separators=(",", ":")))
        for row in rows:
            f.write(",\n    " + json.dumps(row, ensure_ascii=False, separators=(",", ":")))
        f.write("\n  ]")
    f.write("\n}\n")


_ROW_END = object()


class _HashingWriter:
    """Text writer that hashes the UTF-8 bytes it writes (0.1.445).

    The ROM export used to read catalog.json (590 MB) and catalog.index.json back with
    ``read_bytes()`` to hash them, at the export's memory peak."""

    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def write(self, text):
        self.digest.update(text.encode("utf-8"))
        return self.stream.write(text)


def _write_unfiltered(path: Path, payload, row_filter=None):
    """Write the export and return the SHA-256 of the bytes written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            # 0.1.311: canonical export layout, one game per line.
            writer = _HashingWriter(f)
            _stream_export(writer, payload, row_filter)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return writer.digest.hexdigest()
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _write(path: Path,payload,scope=None):
    """``scope``: the link scope of rows that were already filtered upstream (0.1.445)."""
    from app.services import link_health
    public=OUT in path.parents
    before=link_health.revision() if public else '0'
    # 0.1.445: the URLs the filter looks at (the export's link scope): a later change of
    # an unrelated link no longer makes this file stale.
    if scope is None and public and before!='0':
        scope=link_health.ScopeCollector();scope.add_document(payload)
    sha=_write_unfiltered(path,payload,link_health.export_row if public else None)
    if public and before!='0' and before==link_health.revision():
        target='exports/'+str(path.relative_to(ROOT/'exports'))
        link_health.mark_exports(before,[target],scopes={target:scope})
    return sha


def _file_sha256(path: Path) -> str:
    digest=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):digest.update(chunk)
    return digest.hexdigest()


def _stamp(path: Path):
    try:
        stat=path.stat()
    except OSError:
        return None
    return [stat.st_size,stat.st_mtime_ns]


def _recorded_sha(path: Path) -> str:
    """Digest recorded in ``<file>.sha256`` (``"<hex>  <name>"``), or ''."""
    try:
        value=path.with_name(path.name+'.sha256').read_text(encoding='utf-8').split()
    except OSError:
        return ''
    return value[0] if value and re.fullmatch(r'[0-9a-f]{64}',value[0]) else ''


def _kept_sha(path: Path, recorded_stamp, recorded_digest=None) -> str:
    """0.1.445: digest of an unchanged export that does not need rewriting, or ''.

    Rewriting identical bytes changed the mtime of catalog.json, and the ROM snapshot
    (keyed on that mtime) was rebuilt for about 15 minutes for nothing.

    ``recorded_stamp`` and ``recorded_digest`` come from catalog.content.json, written
    after the file and its ``.sha256`` sidecar. The sidecar is trusted only when the stamp
    matches *and* it holds the recorded digest; a stamp match with a missing or different
    sidecar (export stopped between two writes) rehashes the file, whose real digest is
    returned and written back. Without a stamp match the file is kept only when its bytes
    hash to the sidecar or recorded digest; anything else is rewritten as before."""
    stamp=_stamp(path)
    if stamp is None:return ''
    sidecar=_recorded_sha(path)
    recorded=recorded_digest if isinstance(recorded_digest,str) and re.fullmatch(r'[0-9a-f]{64}',recorded_digest) else ''
    if recorded_stamp is not None and list(recorded_stamp)==stamp:
        if recorded and recorded==sidecar:return sidecar
        # The stamp proves this is the file written for the recorded content; only its
        # digest is in doubt.
        return _file_sha256(path)
    known={value for value in (sidecar,recorded) if value}
    if not known:return ''
    actual=_file_sha256(path)
    return actual if actual in known else ''


def _keep_export(path: Path, scope, before) -> bool:
    """Keep an export whose bytes are unchanged (no rewrite, mtime kept); renew its mark.

    0.1.445: the test is exact. A lapsed exclusion leaves the revision as it was, so the
    revision-only test called the file current and kept its old scope digest: the
    automation then saw it stale and rebuilt the ROM catalogue every few minutes. When
    the content digest is unchanged the bytes on disk are what the filter gives now, so
    the mark is renewed with the scope taken before that filter (as ``_write_jsonl``
    does). False when the links moved meanwhile: the caller rewrites the file."""
    from app.services import link_health
    if link_health.exports_current(path,exact=True):return True
    target='exports/'+str(path.relative_to(ROOT/'exports'))
    if before!='0' and before==link_health.revision():
        try:link_health.mark_exports(before,[target],scopes={target:scope})
        except RuntimeError:return False  # links_changed_during_export_retry: rewrite
        return bool(link_health.exports_current(path,exact=True))
    return False


def romsfun_choice(g):
    extra=g.get('extra') or {};identity=extra.get('source_file_identity') or {}
    if extra.get('source')!='ROMSFUN' or identity.get('kind')!='romsfun_game_detail':return ''
    url=identity.get('file_url')
    from app import source_packages
    if (isinstance(url,str) and source_packages.any_hook('source_file_page',url) and re.fullmatch(r'/download/[a-z0-9-]+-\d+/\d+/?',urllib.parse.urlsplit(url).path)
            and any(canonical_url(str(a.get('url') or ''))==canonical_url(url) for a in g.get('artifacts',[]) if isinstance(a,dict))):
        return canonical_url(url)
    return ''


def _key(g: dict):
    common=(str(g.get("platform") or ""), norm(g.get("title")), str((g.get("extra") or {}).get("source") or ""))
    choice=romsfun_choice(g)
    return common+(choice,) if choice else common


def _identity(g: dict) -> str:
    return f"{str(g.get('platform') or 'unknown')}:{norm(g.get('title'))}"


def _read_payload(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _read(path: Path):
    return list(_read_payload(path).get("games") or [])


def _legacy_romspedia_category(g: dict) -> bool:
    """Recognise v0.1.47-v0.1.49 platform landing rows accidentally exported as games."""
    if category_row(g):return True
    extra = g.get('extra') or {}
    page = canonical_url(str(extra.get('page_url') or ''))
    parts = [x for x in urllib.parse.urlsplit(page).path.split('/') if x]
    return (
        len(parts) == 2 and parts[0].casefold() == 'roms'
        and not (g.get('artifacts') or [])
        and bool(re.search(r'(?i)\bROMs\s*$', str(g.get('title') or '')))
    )


def _migrate_game(g: dict, slug: str) -> dict|None:
    """Make old ROM snapshots compatible with the v0.1.50 contract during any export.

    This lets an incremental scan repair the user's existing 17k LoLROMs baseline without
    forcing a full rescan, while removing the old RomsPedia platform rows.
    """
    if not isinstance(g, dict):
        return None
    row = dict(g)
    if slug == 'rom-romspedia' and _legacy_romspedia_category(row):
        return None
    extra = dict(row.get('extra') or {})
    page = extra.get('page_url')
    if page:
        extra['page_url'] = canonical_url(str(page))
    title = str(row.get('title') or '')
    ident = dict(extra.get('rom_identity') or {})
    if not ident:
        ident = parse_rom_variant(title)
        ident['variant_id'] = stable_id(row.get('platform'), ident.get('canonical_title'), title)
    extra['rom_identity'] = ident
    arts=[]; seen=set()
    for raw in row.get('artifacts') or []:
        if not isinstance(raw, dict) or not raw.get('url'):
            continue
        art=dict(raw); art['url']=canonical_url(str(art['url']))
        art['artifact_id']=stable_id(art.get('kind') or 'rom', art['url'])
        if art.get('page_url'): art['page_url']=canonical_url(str(art['page_url']))
        if not art.get('host'):
            art['host']=(urllib.parse.urlsplit(art['url']).hostname or '').lower() or None
        if not art.get('filename') and art.get('resolver_type')!='romsfun':
            art['filename']=urllib.parse.unquote(urllib.parse.urlsplit(art['url']).path.rsplit('/',1)[-1]) or None
        if art['artifact_id'] in seen: continue
        seen.add(art['artifact_id']); arts.append(art)
    row['artifacts']=arts
    extra['download_links']=len(arts)
    row['extra']=extra
    return row


def _digest_payload(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _artifact_count(games: list[dict]) -> int:
    return sum(len(g.get('artifacts') or []) for g in games)


def export_rom_source(slug: str, name: str, items: list[RomCatalogItem], incremental: bool = True, scan_metrics=None):
    path = SRC / f"{slug}.json"
    fresh = [x.game_dict() for x in items]
    if not fresh and not incremental:
        # 0.1.350 (RomsPedia, 19 November 2026): a full scan that returned nothing must not
        # replace a non-empty snapshot as « complete ».
        previous = _read_payload(STATE / f"{slug}.json" if (STATE / f"{slug}.json").is_file() else path)
        if previous.get('games'):
            raise RuntimeError(f'{name} : le scan complet n’a renvoyé aucune entrée ; '
                               f'les {len(previous["games"])} entrées précédentes sont conservées.')
    # 0.1.366: the previous snapshot is also read in full mode, only to count new, updated
    # and removed entries; it is merged only in incremental mode. Before, every full scan
    # reported all its entries as new and never a removal.
    previous_payload = _read_payload(STATE / f"{slug}.json" if (STATE / f"{slug}.json").is_file() else path)
    old_payload = previous_payload if incremental else {}
    old_raw = list(old_payload.get('games') or [])
    migrated = []; legacy_pruned = 0; migrated_changed = []
    for raw in old_raw:
        row = _migrate_game(raw, slug)
        if row is None:
            legacy_pruned += 1
            continue
        if json.dumps(row, sort_keys=True, ensure_ascii=False) != json.dumps(raw, sort_keys=True, ensure_ascii=False):
            migrated_changed.append(row)
        migrated.append(row)
    old = migrated
    merged = {_key(x): x for x in old}
    for x in fresh:
        prior=merged.get(_key(x))
        if incremental and prior and not x.get('artifacts') and prior.get('artifacts'):
            x['artifacts']=[dict(a) for a in prior['artifacts'] if isinstance(a,dict)]
            extra=x.setdefault('extra',{})
            extra['download_links']=len(x['artifacts'])
            extra['artifact_retention']={'state':'retained_unchecked','reason':'fresh_scan_no_artifacts','previousObservedAt':old_payload.get('generatedAt'),'verified':False}
        merged[_key(x)] = x
    games = sorted(merged.values(), key=lambda g: (g.get("platform") or "", norm(g.get("title"))))
    metrics = dict(scan_metrics or {})
    metrics.setdefault('download_links', _artifact_count(fresh))
    previous_scan = old_payload.get('scan') or {}
    previous_complete = bool(previous_scan.get('snapshot_complete', previous_scan.get('mode') == 'full'))
    metrics['snapshot_complete'] = bool(not metrics.get('full_scan_in_progress') and (not incremental or (old and previous_complete)))
    metrics['legacy_pruned'] = legacy_pruned
    metrics['baseline_migrated'] = len(old) if old_raw else 0
    metrics['baseline_rewritten'] = len(migrated_changed)
    payload = {
        "schema": "romdeck-source-v1",
        "domain": "rom",
        "source": slug,
        "sourceName": name,
        "generatedAt": now(),
        "scan": {"mode": "incremental" if incremental else "full", **metrics},
        "games": games,
    }
    _write(path, payload)
    _write(STATE / f"{slug}.json", payload)

    if incremental:
        old_map = {_key(x): x for x in old}
    else:
        old_map = {}
        for raw in previous_payload.get('games') or []:
            row = _migrate_game(raw, slug)
            if row is not None:
                old_map[_key(row)] = row
        del previous_payload
    new_map = {_key(x): x for x in games}
    fresh_map = {_key(x): x for x in fresh}
    created_keys = [k for k in fresh_map if k not in old_map]
    updated_keys = [k for k in fresh_map if k in old_map and json.dumps(fresh_map[k], sort_keys=True) != json.dumps(old_map[k], sort_keys=True)]
    removed_keys = [k for k in old_map if k not in new_map] if not incremental else []
    created, updated, removed = len(created_keys), len(updated_keys), len(removed_keys)

    manifest_path = OUT / "manifests" / f"{slug}.json"
    changed_limit = 200
    manifest = {
        "schema": "gamesourcehub-rom-scan-manifest-v1",
        "source": slug,
        "sourceName": name,
        "generatedAt": payload["generatedAt"],
        "scanMode": payload["scan"]["mode"],
        "snapshotComplete": metrics['snapshot_complete'],
        "counts": {
            "items": len(games),
            "fresh_scanned": len(fresh),
            "new_items": created,
            "updated_items": updated,
            "removed_items": removed,
            "artifacts": _artifact_count(games),
            "fresh_artifacts": _artifact_count(fresh),
            "migrated_items": len(migrated_changed),
            "legacy_pruned": legacy_pruned,
        },
        "scan": metrics,
        "snapshot_sha256": _digest_payload(payload),
        "changed": {
            "created": [_identity(fresh_map[k]) for k in created_keys[:changed_limit]],
            "updated": [_identity(fresh_map[k]) for k in updated_keys[:changed_limit]],
            "removed": [_identity(old_map[k]) for k in removed_keys[:changed_limit]],
            "migrated": [_identity(x) for x in migrated_changed[:changed_limit]],
            "truncated": any(len(xs) > changed_limit for xs in (created_keys, updated_keys, removed_keys, migrated_changed)),
        },
    }
    _write(manifest_path, manifest)
    return {
        "items": len(games),
        "uris": _artifact_count(games),
        "artifacts": _artifact_count(games),
        "fresh_scanned": len(fresh),
        "new_items": created,
        "updated_items": updated,
        "removed_items": removed,
        "path": str(path),
        "manifest": str(manifest_path.relative_to(ROOT)),
        "snapshot_sha256": manifest["snapshot_sha256"],
        "snapshot_complete": metrics['snapshot_complete'],
        "legacy_pruned": legacy_pruned,
        "migrated_items": len(migrated_changed),
        "changed": {"rom_source": bool(created or updated or removed or legacy_pruned or migrated_changed or not old)},
    }


def _merge_artifacts(current: dict, incoming: dict) -> None:
    arts = current.setdefault('artifacts', [])
    seen = {str(a.get('artifact_id') or a.get('url') or '') for a in arts if isinstance(a, dict)}
    for a in incoming.get('artifacts') or []:
        if not isinstance(a, dict):
            continue
        key = str(a.get('artifact_id') or a.get('url') or '')
        if not key or key in seen:
            continue
        seen.add(key); arts.append(dict(a))


def _rom_family_key(g: dict) -> tuple[str, str, str]:
    extra = g.get('extra') or {}
    ident = extra.get('rom_identity') or {}
    return (str(g.get('platform') or ''), norm(ident.get('canonical_title') or g.get('title')), ident.get('content_type') or 'game')


def _enrich_variant_metadata(games: list[dict]) -> None:
    """Share safe descriptive metadata across regional/revision variants of one title.

    Artifacts are never shared here: a USA/Europe/Rev1 ROM must keep its own download.
    Only cover/description/developer/publisher/genres are filled when missing.
    """
    best: dict[tuple[str,str,str], dict] = {}
    sources: dict[tuple[str,str,str], list[str]] = {}
    for g in games:
        key = _rom_family_key(g)
        cur = best.setdefault(key, {})
        extra = g.get('extra') or {}
        src = str(extra.get('source') or '')
        if src:
            sources.setdefault(key, [])
            if src not in sources[key]: sources[key].append(src)
        imgs = g.get('images') or {}
        if not cur.get('cover') and imgs.get('cover'): cur['cover'] = imgs.get('cover')
        for field in ('description','developer','publisher'):
            if not cur.get(field) and g.get(field): cur[field] = g.get(field)
        if not cur.get('genres') and g.get('genres'): cur['genres'] = list(g.get('genres') or [])
    for g in games:
        key = _rom_family_key(g); meta = best.get(key) or {}
        imgs = g.setdefault('images', {})
        if not imgs.get('cover') and meta.get('cover'): imgs['cover'] = meta['cover']
        for field in ('description','developer','publisher'):
            if not g.get(field) and meta.get(field): g[field] = meta[field]
        if not g.get('genres') and meta.get('genres'): g['genres'] = list(meta['genres'])
        ex = g.setdefault('extra', {})
        ex['metadata_origins'] = sources.get(key, [])


def _declared_size(game: dict):
    value=(game.get('extra') or {}).get('catalog_size')
    if isinstance(value,int) and not isinstance(value,bool) and value>0:return value
    artifacts=game.get('artifacts') or []
    if len(artifacts)==1 and isinstance(artifacts[0],dict):
        value=artifacts[0].get('size_bytes')
        if isinstance(value,int) and not isinstance(value,bool) and value>0:return value
    return None


def _rom_families(games: list[dict]) -> list[dict]:
    groups: dict[tuple[str,str,str], list[dict]] = {}
    for g in games:
        groups.setdefault(_rom_family_key(g), []).append(g)
    out=[]
    for (platform, _norm_title, content_type), rows in groups.items():
        first=rows[0]; ex=first.get('extra') or {}; ident=ex.get('rom_identity') or {}
        canonical=ident.get('canonical_title') or first.get('title')
        variants=[]; origins=[]; cover=None
        for g in rows:
            gx=g.get('extra') or {}; gi=gx.get('rom_identity') or {}; arts=g.get('artifacts') or []
            for src in gx.get('origins') or ([gx.get('source')] if gx.get('source') else []):
                if src and src not in origins: origins.append(src)
            if not cover: cover=(g.get('images') or {}).get('cover')
            variants.append({
                'variant_id': gi.get('variant_id'), 'title': g.get('title'), 'regions': gi.get('regions') or [],
                'languages': gi.get('languages') or [], 'revision': gi.get('revision'), 'flags': gi.get('flags') or [],
                'content_type': gi.get('content_type') or 'game', 'size_bytes': _declared_size(g),
                'artifact_count': len(arts), 'origins': gx.get('origins') or ([gx.get('source')] if gx.get('source') else []),
            })
        out.append({
            'family_id': hashlib.sha1((f'{platform}\0{_norm_title}'+('' if content_type=='game' else '\0'+content_type)).encode()).hexdigest()[:20],
            'content_type':content_type,
            'platform': platform, 'canonical_title': canonical, 'cover': cover, 'origins': origins,
            'variant_count': len(variants), 'variants': variants,
        })
    return sorted(out,key=lambda x:(x['platform'],norm(x['canonical_title'])))


def _rom_index_games(games: list[dict]) -> list[dict]:
    out = []
    for g in games:
        extra = g.get('extra') or {}
        ident = extra.get('rom_identity') or {}
        images = g.get('images') or {}
        arts = g.get('artifacts') or []
        out.append({
            'title': g.get('title'),
            'canonical_title': ident.get('canonical_title') or g.get('title'),
            'platform': g.get('platform'),
            'regions': ident.get('regions') or [],
            'languages': ident.get('languages') or [],
            'revision': ident.get('revision'),
            'flags': ident.get('flags') or [],
            'content_type': ident.get('content_type') or 'game',
            'is_system_asset':ident.get('is_system_asset',False),'content_type_provenance':ident.get('content_type_provenance'),'content_verified':False,
            'variant_id': ident.get('variant_id'),
            'cover': images.get('cover'),
            'size_bytes': _declared_size(g),
            'artifact_count': len(arts),
            'origins': extra.get('origins') or [extra.get('source')] if extra.get('source') else [],
        })
    return out


_BUILD_LOCK = __import__('threading').Lock()


def build_rom_unified():
    """Rebuild the unified ROM catalogue, one build at a time (0.1.370).

    Start-up now runs it in the background; a source scan finishing meanwhile waits for
    the running build instead of writing the same files concurrently.

    0.1.445: never next to the PC rebuild (admission.big_build, taken first).
    """
    import time
    from app.services import admission
    requested = time.monotonic()
    with admission.big_build("rom_build"), _BUILD_LOCK:
        # 0.1.445: a caller that waited while another build ran gets its result when that
        # build started after this request (it read every source written before it).
        last = _LAST_OK[0]
        if last is not None and last[0] >= requested and isinstance(last[1], dict):
            return {**last[1], "coalesced": True}
        started = time.monotonic()
        _LAST_OK[0] = None
        # 0.1.454: the inputs are read before the build (a source written meanwhile only
        # makes the next check see a change), the record is dropped while it runs and
        # written back only when it succeeds.
        try:
            inputs = _unified_inputs_now()
        except Exception:
            inputs = None  # unreadable: no record, the next scan rebuilds
        _forget_unified_inputs()
        result = None
        if _isolated():
            try:
                result = _build_in_child()
            except _ChildUnavailable:
                pass  # could not start a process: build here, as before 0.1.379
        if result is None:
            result = _build_rom_unified()
        _LAST_OK[0] = (started, result)
        if inputs is not None:
            _record_unified_inputs(inputs)
        return result


# ------------------------------------------------- unchanged inputs (0.1.454, SP-01)
#
# A ROM scan that found nothing new still rewrote its source file (new generatedAt and
# scan block), and the whole ROM catalogue was rebuilt: a child process at 2.5 GiB for
# about 15 minutes, for identical exports. The record below says which inputs the last
# successful build read.
#
# ``_build_rom_unified`` reads from each source file only its ``games`` array (``_read``),
# plus the file name (``p.stem`` as the fallback origin, ``len(paths)`` in the stats); the
# ``scan`` block (``snapshot_complete`` included), ``generatedAt`` and ``sourceName`` are
# never read. Besides the files, its output depends on the code (``__version__``), on the
# installed extensions (``source_packages.any_hook`` in ``normalize_game`` and
# ``romsfun_choice``) and on the link state (checked separately, exactly as the build's own
# ``_keep_export`` does). The record holds the digest of each file's ``games`` rows, keyed
# by name, with the file's stamp so an untouched file is not hashed again.

_GAMES_PREFIX = b'  "games": '


def _unified_inputs_path() -> Path:
    # Beside the source manifests, never inside: _build_rom_unified globs STATE/*.json.
    return STATE.parent / "romdeck-unified-inputs.json"


def _effective_source_paths() -> dict:
    """The files ``_build_rom_unified`` reads, by name (a STATE file wins over SRC)."""
    paths = {p.name: p for p in sorted(SRC.glob("*.json"))}
    paths.update({p.name: p for p in sorted(STATE.glob("*.json"))})
    return paths


def _hash_rows(digest, rows) -> int:
    count = 0
    for row in rows:
        digest.update(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
        count += 1
    return count


def _games_digest_streamed(path: Path):
    """Digest of the ``games`` rows of a file in the export layout (``_stream_export``:
    top-level keys on their own two-space line, one compact row per line), read line by
    line; ``None`` when the file does not have that layout."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        if stream.readline() != b"{\n":
            return None
        state = "head"
        for line in stream:
            if state == "head":
                if not line.startswith(_GAMES_PREFIX):
                    continue
                rest = line[len(_GAMES_PREFIX):]
                if rest.rstrip(b",\n") == b"[]":
                    state = "done"
                    continue
                if rest != b"[\n":
                    return None
                state = "rows"
            elif state == "rows":
                if line in (b"  ]\n", b"  ],\n", b"  ]"):
                    state = "done"
                    continue
                if not line.startswith(b"    "):
                    return None
                row = line[4:].rstrip(b"\n")
                if row.endswith(b","):
                    row = row[:-1]
                # The rows were written with json.dumps(..., ensure_ascii=False,
                # separators=(",", ":")): their bytes are what the fallback hashes.
                digest.update(row)
                digest.update(b"\n")
            elif line.startswith(_GAMES_PREFIX):
                return None  # a second "games" key: let the parser decide
    if state == "rows":
        return None  # truncated
    return digest.hexdigest()


def _games_digest(path: Path) -> str:
    """SHA-256 of the ``games`` rows ``_read(path)`` returns, one compact JSON row per line."""
    try:
        streamed = _games_digest_streamed(path)
    except OSError:
        streamed = None
    if streamed is not None:
        return streamed
    digest = hashlib.sha256()
    _hash_rows(digest, _read(path))
    return digest.hexdigest()


def _packages_digest() -> str:
    try:
        from app import source_packages
        rows = sorted((str(pkg), str(info.get("version") or ""), str(info.get("digest") or ""), str(info.get("status") or ""))
                      for pkg, info in dict(source_packages.PACKAGES).items())
    except Exception:
        rows = [("unknown",)]
    return hashlib.sha256(json.dumps(rows).encode("utf-8")).hexdigest()


def _read_inputs_record() -> dict:
    record = _read_sidecar(_unified_inputs_path())
    return record if record.get("schema") == "romdeck-unified-inputs-v1" else {}


def _unified_inputs_now(previous: dict | None = None) -> dict:
    """What a build started now would read. A file whose stamp matches ``previous`` keeps
    its recorded digest; any other file is hashed."""
    from app import __version__
    previous = _read_inputs_record() if previous is None else previous
    known = previous.get("files") if isinstance(previous.get("files"), dict) else {}
    files = {}
    for name, path in _effective_source_paths().items():
        stamp = _stamp(path)
        if stamp is None:
            continue
        prior = known.get(name) if isinstance(known.get(name), dict) else {}
        if prior.get("stamp") == stamp and re.fullmatch(r"[0-9a-f]{64}", str(prior.get("games") or "")):
            files[name] = {"stamp": stamp, "games": prior["games"]}
        else:
            files[name] = {"stamp": stamp, "games": _games_digest(path)}
    return {"schema": "romdeck-unified-inputs-v1", "version": __version__,
            "packages": _packages_digest(), "files": files}


def _forget_unified_inputs() -> None:
    try:
        _unified_inputs_path().unlink()
    except OSError:
        pass


def _record_unified_inputs(inputs: dict) -> None:
    try:
        record = dict(inputs)
        record["content"] = _stamp(OUT / "catalog.content.json")
        _write_text(_unified_inputs_path(), json.dumps(record, sort_keys=True) + "\n")
    except OSError:
        _forget_unified_inputs()


def _comparable(inputs: dict) -> tuple:
    files = inputs.get("files") if isinstance(inputs.get("files"), dict) else {}
    return (inputs.get("version"), inputs.get("packages"),
            sorted((name, (row or {}).get("games")) for name, row in files.items()))


def _exports_current_for_links() -> bool:
    from app.services import link_health
    targets = ["exports/" + str((OUT / name).relative_to(ROOT / "exports"))
               for name in ("catalog.json", "catalog.index.json", "catalog.jsonl")]
    return not link_health.stale_exports(targets, exact=True)


def unified_inputs_unchanged() -> bool:
    """True when the last successful ROM build read exactly the ``games`` rows the source
    files hold now (whatever their ``generatedAt``/``scan`` blocks), with the same code and
    extensions, its exports are in place and still current for the link state."""
    record = _read_inputs_record()
    if not record:
        return False
    for name in ("catalog.json", "catalog.index.json", "catalog.jsonl", "catalog.content.json"):
        if not (OUT / name).is_file():
            return False
    # Another writer of the exports (a build that failed half-way, a restore) moved it.
    if record.get("content") != _stamp(OUT / "catalog.content.json"):
        return False
    try:
        if not _exports_current_for_links():
            return False
    except Exception:
        return False
    return _comparable(_unified_inputs_now(record)) == _comparable(record)


# Last successful build of this process (request-time coalescing, 0.1.445).
_LAST_OK: list = [None]


class _ChildUnavailable(Exception):
    pass


def _isolated() -> bool:
    """0.1.379: the export runs in a child process. Its 2.5 GiB peak left 750 MiB to 1 GiB
    of fragmented heap in the server process (live objects: a few MiB, measured on the
    production data); the system gets everything back when the child exits."""
    if os.getenv("PYTEST_CURRENT_TEST") and os.getenv("GSH_ROM_EXPORT_ISOLATED") is None:
        return False
    return os.getenv("GSH_ROM_EXPORT_ISOLATED", "1").strip().casefold() not in {"0", "false", "no", "off"}


def _child_cli(result_path: str) -> None:
    """Entry point of the child process (``python -c``); the result goes to a file."""
    # 0.1.445: on a memory overflow the kernel ends this export (retried later), not the server.
    from app.services.child_build import prefer_oom_kill
    prefer_oom_kill()
    try:
        outcome = {"status": "ok", "value": _build_rom_unified()}
    except BaseException as exc:
        outcome = {"status": "error", "value": f"{type(exc).__name__}: {exc}"[:2000]}
    Path(result_path).write_text(json.dumps(outcome), encoding="utf-8")


def _build_in_child():
    import subprocess
    import sys
    code_root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="gsh-rom-export-") as tmp:
        result = Path(tmp) / "result.json"
        command = [sys.executable, "-c", "import sys;from app.services.rom_exporter import _child_cli;_child_cli(sys.argv[1])", str(result)]
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(x for x in (str(code_root), os.environ.get("PYTHONPATH", "")) if x)}
        try:
            process = subprocess.run(command, cwd=str(code_root), env=env, stdin=subprocess.DEVNULL, check=False)
        except OSError as exc:
            raise _ChildUnavailable(str(exc)) from exc
        try:
            outcome = json.loads(result.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise RuntimeError(f"export ROM interrompu (processus terminé, code {process.returncode})") from None
    if outcome.get("status") != "ok":
        raise RuntimeError(outcome.get("value") or "export ROM en échec")
    return outcome["value"]


def _build_rom_unified():
    groups = {}
    origins = {}
    quarantined_categories=0
    paths = {p.name: p for p in sorted(SRC.glob("*.json"))}
    paths.update({p.name: p for p in sorted(STATE.glob("*.json"))})
    for p in paths.values():
        for g in _read(p):
            if category_row(g):
                quarantined_categories+=1;continue
            # 0.1.454 (RP-09): each row is read fresh from its file and owned here; the
            # defensive deep copy of every row cost seconds and doubled the peak.
            g=normalize_game(g, inplace=True)
            key = (str(g.get("platform") or ""), norm(g.get("title")), (g.get('extra') or {}).get('rom_identity',{}).get('content_type') or 'game')
            choice=romsfun_choice(g)
            if choice:key=key+(choice,)
            if key not in groups:
                groups[key] = dict(g)
                groups[key]['artifacts'] = [dict(a) for a in (g.get('artifacts') or []) if isinstance(a, dict)]
                origins[key] = []
            src = str((g.get("extra") or {}).get("source") or p.stem)
            if src not in origins[key]:
                origins[key].append(src)
            cur = groups[key]
            for field in ("description", "release_date", "developer", "publisher"):
                if not cur.get(field) and g.get(field):
                    cur[field] = g[field]
            ci = cur.setdefault("images", {})
            gi = g.get("images") or {}
            for k in ("cover", "hero", "logo"):
                if not ci.get(k) and gi.get(k):
                    ci[k] = gi[k]
            _merge_artifacts(cur, g)
            # Prefer the richest rom identity while keeping the exact variant title as key.
            ce = cur.setdefault('extra', {})
            ge = g.get('extra') or {}
            if not ce.get('rom_identity') and ge.get('rom_identity'):
                ce['rom_identity'] = ge['rom_identity']
            if not ce.get('catalog_size') and ge.get('catalog_size'):
                ce['catalog_size'] = ge['catalog_size']
    games = []
    for key, g in groups.items():
        extra = dict(g.get("extra") or {})
        extra["origins"] = origins[key]
        extra['download_links'] = len(g.get('artifacts') or [])
        g = dict(g); g["extra"] = extra
        games.append(g)
    # 0.1.322: the merge groups are not needed any more; keep one copy of the catalogue.
    groups.clear(); origins.clear()
    _enrich_variant_metadata(games)
    from app.services import link_health
    # 0.1.445: the link scope is taken before the filter (a restored URL must count too).
    scope=None;before=link_health.revision()
    if before!='0':
        scope=link_health.ScopeCollector();scope.add_document({'games':games})
    games=link_health.export_document({'games':games})['games']
    for game in games:
        game['extra']={**(game.get('extra') or {}),'download_links':len(game.get('artifacts') or [])}
    games.sort(key=lambda g: (g.get("platform") or "", norm(g.get("title"))))
    payload = {
        "schema": "romdeck-source-v1",
        "domain": "rom",
        "generatedAt": now(),
        "quality": {"quarantinedCategoryRows":quarantined_categories,"contentTypeCounts":{k:sum((g.get("extra") or {}).get("rom_identity",{}).get("content_type")==k for g in games) for k in CONTENT_TYPES}},
        "games": games,
        "stats": {"games": len(games), "sources": len(paths), "artifacts": _artifact_count(games), "quarantined_categories":quarantined_categories},
    }
    # 0.1.322: compare by content digest instead of parsing the previous 100+ MB catalogue
    # (it doubled the export's peak memory). The digest and its generatedAt live in a sidecar.
    content=_content_digest(games,payload['stats'])
    previous=_read_sidecar(OUT/'catalog.content.json')
    unchanged=previous.get('contentSha256')==content and (OUT/'catalog.json').is_file()
    if unchanged:payload['generatedAt']=previous.get('generatedAt') or payload['generatedAt']
    # 0.1.445: an unchanged catalogue keeps its file (and its mtime); the rows were
    # filtered by the link state above, so the same digest means the same bytes. The
    # kept file must end up current for the exact link test, else it is rewritten.
    sha=_kept_sha(OUT/'catalog.json',previous.get('catalogStamp'),previous.get('catalogSha256')) if unchanged else ''
    if not (sha and _keep_export(OUT/'catalog.json',scope,before)):
        sha=_write(OUT/'catalog.json',payload,scope)
    jsonl_sha=previous.get('jsonlSha256') if unchanged else ''
    if not (jsonl_sha and _kept_jsonl(OUT/'catalog.jsonl',jsonl_sha,previous.get('jsonlStamp'))
            and _keep_export(OUT/'catalog.jsonl',scope,before)):
        jsonl_sha=_write_jsonl(OUT/'catalog.jsonl',games,scope)
    stats=payload['stats'];generated=payload['generatedAt']
    del payload
    index = {
        'schema': 'romdeck-index-v1',
        'domain': 'rom',
        'generatedAt': generated,
        'stats': stats,
        'games': _rom_index_games(games),
        'families': _rom_families(games),
    }
    n_games=len(games)
    # The full rows are not needed any more: the index rows are smaller copies.
    games=None
    index_content=_content_digest(index['games']+index['families'],{**index['stats'],'generatedAt':index['generatedAt']})
    unchanged_index=previous.get('indexSha256')==index_content and (OUT/'catalog.index.json').is_file()
    index_sha=_kept_sha(OUT/'catalog.index.json',previous.get('indexStamp'),previous.get('indexFileSha256')) if unchanged_index else ''
    if not (index_sha and _keep_export(OUT/'catalog.index.json',scope,before)):
        index_sha=_write(OUT/'catalog.index.json',index,scope)
    index=None
    # 0.1.445: the sidecars first, catalog.content.json last. A recorded stamp then always
    # comes with its sidecar: an export stopped in between (OOM kill, ENOSPC, restart)
    # leaves the previous content digest, so the next run rewrites instead of keeping.
    _write_text(OUT / "catalog.json.sha256",f"{sha}  catalog.json\n")
    _write_text(OUT/'catalog.index.json.sha256',f'{index_sha}  catalog.index.json\n')
    _write_text(OUT/'catalog.content.json',json.dumps({'contentSha256':content,'generatedAt':generated,'indexSha256':index_content,
        'catalogStamp':_stamp(OUT/'catalog.json'),'catalogSha256':sha,
        'indexStamp':_stamp(OUT/'catalog.index.json'),'indexFileSha256':index_sha,
        'jsonlSha256':jsonl_sha,'jsonlStamp':_stamp(OUT/'catalog.jsonl')},sort_keys=True)+'\n')
    return {
        "games": n_games, "sources": stats["sources"], "artifacts": stats['artifacts'],
        "path": str(OUT / "catalog.json"), "jsonl": str(OUT / "catalog.jsonl"), "sha256": sha,
        "index": str(OUT / 'catalog.index.json'), "index_sha256": index_sha,
    }


def _kept_jsonl(path: Path, sha: str, recorded_stamp) -> bool:
    """0.1.445: catalog.jsonl holds the same filtered rows as catalog.json; an unchanged
    catalogue keeps it when its stamp (or bytes) still match the recorded digest."""
    stamp=_stamp(path)
    if stamp is None or not re.fullmatch(r'[0-9a-f]{64}',str(sha or '')):return False
    if recorded_stamp is not None and list(recorded_stamp)==stamp:return True
    return _file_sha256(path)==sha


def _content_digest(rows, stats) -> str:
    digest=hashlib.sha256(json.dumps(stats,sort_keys=True,ensure_ascii=False).encode())
    for row in rows:
        digest.update(b'\n');digest.update(json.dumps(row,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode())
    return digest.hexdigest()


def _read_sidecar(path: Path) -> dict:
    try:
        value=json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError):
        return {}


def _write_text(path: Path, text: str):
    if path.is_file() and path.read_text(encoding='utf-8')==text:return
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix=path.name+'.',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as stream:
            stream.write(text);stream.flush();os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        try:os.unlink(name)
        except FileNotFoundError:pass


def _write_jsonl(path: Path, games, scope=None):
    from app.services import link_health
    before=link_health.revision()
    upstream=scope is not None
    if scope is None and before!='0':scope=link_health.ScopeCollector()
    def filtered(rows):
        for row in rows:
            if scope is not None and not upstream:scope.add_row(row)
            value=link_health.export_row(row)
            if value is not None:yield value
    games=filtered(games)
    fd,name=tempfile.mkstemp(prefix=path.name+'.',dir=path.parent)
    try:
        digest=hashlib.sha256()
        with os.fdopen(fd,'wb') as stream:
            for game in games:
                line=(json.dumps(game,ensure_ascii=False,separators=(',',':'))+'\n').encode()
                stream.write(line);digest.update(line)
            stream.flush();os.fsync(stream.fileno())
        previous=hashlib.sha256()
        if path.is_file():
            with path.open('rb') as stream:
                for chunk in iter(lambda:stream.read(1024*1024),b''):previous.update(chunk)
            if previous.digest()==digest.digest():
                if before!='0' and before==link_health.revision():link_health.mark_exports(before,[path],scopes={path:scope})
                return digest.hexdigest()
        os.replace(name,path)
        if before!='0' and before==link_health.revision():link_health.mark_exports(before,[path],scopes={path:scope})
        return digest.hexdigest()
    finally:
        try:os.unlink(name)
        except FileNotFoundError:pass
