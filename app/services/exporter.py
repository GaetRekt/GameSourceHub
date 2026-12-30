from __future__ import annotations

import gc
import hashlib
import json
import os
import re
from itertools import zip_longest
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from app.services.catalog_publication import public_catalog_item, public_catalog_document
from app import memo
from app.services.link_digest import digest as link_digest
from app.catalog import download_options_cache
from app.catalog import CatalogItem, canonical_source_identity, classify_download_readiness, is_known_test_fixture, item_from_manifest_dict, merge_duplicate_items, sanitize_steam_identity_conflicts, stable_uri_id, utc_now, _cross_item_uri_identity, _download_uri_identity, _release_compatibility_keys
from app.services import build_memory, child_build, source_runtime, storefront, store_downloads
from app.services.resolver_advertisement import apply_to_catalog_object as apply_runtime_resolver_advertisement
from app.services.catalog_discovery import apply_to_catalog_object as apply_catalog_discovery
from app.services.media_cache import MediaStager, apply_to_catalog_object as apply_media_service_advertisement, register_catalog_items as register_media_catalog_items
from app.services.identity import apply_identity_bindings, auto_enrich_identity_bindings, settle_stated_year_marks, reapply_stated_year_marks, classify_unresolved_identity_content, enrich_items_from_igdb, reconcile_auxiliary_parent_content, reconcile_exact_lookup_families, reconcile_igdb_alternative_names, reconcile_identity_siblings, reconcile_local_identity_closure, reconcile_mod_parent_content, reconcile_safe_parent_content, reconcile_full_game_bundle_parent_content, reconcile_gog_product_ownership, has_trusted_external_identity, display_title_for, reapply_shared_igdb_detachments, reconcile_shared_igdb_children, _igdb_game_metadata, dlc_bundle_candidate_igdb_ids, shared_igdb_candidate_ids, reconcile_dlc_named_full_bundles, reapply_dlc_named_full_bundles, normalized_title, lookup_title, _provider_equivalent_title_key, _identity_explicit_title_year, _semantic_release_class, strong_ids
from app.services.maintenance import get_settings
from app.paths import state_root

ROOT = state_root()
EXPORTS = ROOT / "exports"
STATE_MANIFESTS = ROOT / "data" / "source-manifests"
COMPLETE_MANIFESTS = ROOT / "data" / "source-manifests-complete"
DURABLE_UNIFIED = ROOT / "data" / "unified" / "catalog.json"
_unified_lock = threading.Lock()


def _generation_lock_path() -> Path:
    return _LOCK_FILE_OVERRIDE[0] or (DURABLE_UNIFIED.parent / ".build-generation.lock")


def _generation_file() -> Path:
    return _GENERATION_FILE_OVERRIDE[0] or (DURABLE_UNIFIED.parent / ".build-generation")


# 0.1.445: the final writes of a rebuild running in a child process take the same lock as
# the server's own writers (header patches, catalogue overrides, state restore): a thread
# lock plus a file lock (see child_build.CrossProcessRLock).
_unified_generation_lock = child_build.CrossProcessRLock(_generation_lock_path)
_unified_generation = 0
# Set in a child process: the generation the server last wrote (``_generation_file``) is
# the one its final write barrier compares with, not this process's own counter.
_GENERATION_FILE_OVERRIDE: list[Path | None] = [None]
_LOCK_FILE_OVERRIDE: list[Path | None] = [None]
_GENERATION_FROM_FILE = [False]
# A second way to tell a running child its build is stale, outside ``data/`` (a temporary
# folder): ``invalidate_unified_builds`` writes it even when the generation file cannot be
# written (wrong owner, full disk). Server side: markers of the children in flight; child
# side: its own marker.
_CHILD_STALE_MARKERS: set[Path] = set()
_STALE_MARKER_OVERRIDE: list[Path | None] = [None]
STATE_CHANGE_REFUSED = (
    "Restauration arrêtée avant toute modification. Une reconstruction du catalogue PC en cours "
    "n’a pas pu être prévenue ; réessaie quand elle sera terminée."
)


def unified_build_in_progress() -> bool:
    """Read-only publication state; never acquire or wait on the build lock."""
    return _unified_lock.locked()


class StaleUnifiedBuildError(RuntimeError):
    """Raised when durable state changed while an expensive unified build was running."""


def invalidate_unified_builds(reason: str = "state_changed") -> int:
    """Invalidate any in-flight unified build without waiting for its network phase.

    State restore uses this before committing imported manifests. A build that started
    from the previous state may continue its identity lookups, but it is prevented from
    publishing stale unified files once it reaches the final write phase.
    """
    global _unified_generation
    with _unified_generation_lock:
        _unified_generation += 1
        # 0.1.445: a restored or changed state never counts as already built.
        try:
            _forget_unified_inputs()
        except OSError:
            pass
        published = _publish_generation(_unified_generation)
        marked = _mark_children_stale()
        if not published and not marked:
            # 0.1.445: a rebuild running in a child process reads the generation from the
            # file; neither the file nor its marker could be written, so it would publish
            # over the new state. Refuse the change instead (fail closed).
            raise RuntimeError(STATE_CHANGE_REFUSED)
        return _unified_generation


def _mark_children_stale() -> bool:
    """Write the stale marker of every rebuild running in a child process (lock held).
    False when one of them could not be written."""
    ok = True
    for marker in list(_CHILD_STALE_MARKERS):
        try:
            marker.write_text("1", encoding="ascii")
        except OSError as exc:
            ok = False
            print(f"[GameSourceHub] ⚠️ Reconstruction du catalogue PC non prévenue ({type(exc).__name__}: {exc}).", flush=True)
    return ok


def _publish_generation(value: int) -> bool:
    """Write the generation where a rebuild running in a child process reads it (0.1.445).
    Called with ``_unified_generation_lock`` held."""
    path = _generation_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(str(int(value)), encoding="ascii")
        os.replace(tmp, path)
        return True
    except OSError as exc:
        print(f"[GameSourceHub] ⚠️ Génération du catalogue non enregistrée ({type(exc).__name__}: {exc}).", flush=True)
        return False


def _barrier_generation() -> int | None:
    """Generation compared at the final write barrier (lock held). In a child process it is
    the server's, read from the file; an unreadable file counts as changed (``None``)."""
    if not _GENERATION_FROM_FILE[0]:
        return _unified_generation
    marker = _STALE_MARKER_OVERRIDE[0]
    if marker is not None:
        try:
            if marker.exists():
                return None  # the server invalidated this build without updating the file
        except OSError:
            return None
    try:
        return int(_generation_file().read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _stale_generation(expected_generation: int | None) -> int | None | bool:
    """False when the build may publish; otherwise the generation it found instead."""
    if expected_generation is None:
        return False
    found = _barrier_generation()
    return False if found == expected_generation else found


def _current_unified_generation() -> int:
    with _unified_generation_lock:
        return int(_unified_generation)


class SuspiciousExportError(RuntimeError):
    pass


def _preserve_known_metadata(old: CatalogItem, fresh: CatalogItem) -> CatalogItem:
    """Keep previously known site metadata when an incremental scrape omits a field."""
    old_uris = {_download_uri_identity(u): u for u in old.uris if u and u.url}
    for uri in fresh.uris:
        previous = old_uris.get(_download_uri_identity(uri))
        if previous is None:
            continue
        if getattr(uri, "package_type", "unknown") == "unknown" and getattr(previous, "package_type", "unknown") != "unknown":
            uri.package_type = previous.package_type
            uri.requires_existing_game = previous.requires_existing_game
            uri.install_mode = previous.install_mode
            uri.target_version = previous.target_version
            uri.requires_version = previous.requires_version
            uri.package_confidence = previous.package_confidence
            uri.classification_reason = previous.classification_reason
    for attr in (
        "version", "size_bytes", "size_text", "multiplayer", "coop", "language_count", "multi_language",
        "release_store", "release_group", "emulator", "has_dlc", "all_dlcs", "dlc_count", "has_bonus",
        "bonus_count", "steam_appid", "source_added_at", "release_date", "published_at", "updated_at",
        "archive_password", "coop_slots", "multi_slots", "description", "rating", "rating_count",
        "aggregated_rating", "aggregated_rating_count", "total_rating", "total_rating_count",
        "game_type", "game_status", "igdb_url", "parent_game_id", "release_variant", "hypervisor_bypass",
        "hypervisor_required", "hypervisor_provider", "hypervisor_guide_url", "hypervisor_requires_virtualization",
        "hypervisor_requires_reboot", "hypervisor_requires_test_signing",
    ):
        if getattr(fresh, attr) is None and getattr(old, attr) is not None:
            setattr(fresh, attr, getattr(old, attr))
    for attr in (
        "languages", "dlcs", "bonuses", "artworks", "screenshots", "genres", "developers", "publishers",
        "game_modes", "themes", "franchises", "collections", "player_perspectives", "alternative_names",
        "language_supports", "websites", "videos", "hypervisor_cpu_support",
    ):
        if not getattr(fresh, attr, None) and getattr(old, attr, None): setattr(fresh, attr, list(getattr(old, attr)))
    if not fresh.multiplayer_details and old.multiplayer_details:
        fresh.multiplayer_details = dict(old.multiplayer_details)
    if not fresh.external_ids and old.external_ids:
        fresh.external_ids = dict(old.external_ids)
    elif old.external_ids:
        fresh.external_ids = {**dict(old.external_ids), **dict(fresh.external_ids or {})}
    if not fresh.artwork and old.artwork:
        fresh.artwork = dict(old.artwork)
    elif old.artwork:
        # Fresh page metadata wins, old media fills gaps only.
        fresh.artwork = {**dict(old.artwork), **dict(fresh.artwork or {})}
    if not fresh.play_via and old.play_via:
        fresh.play_via = list(old.play_via)
    if not fresh.platforms and old.platforms:
        fresh.platforms = list(old.platforms)
    merged_extra = dict(old.extra or {})
    merged_extra.update(fresh.extra or {})
    fresh.extra = merged_extra
    return fresh


def _json_semantic(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _json_semantic(v) for k, v in obj.items() if k not in {"generatedAt", "scraped_at"}}
    if isinstance(obj, list):
        return [_json_semantic(v) for v in obj]
    return obj


def _compact_rows(value: Any) -> bool:
    # Same rule as the streamed writer: every non-empty top-level array, one row per line.
    return isinstance(value, list) and bool(value)


def _render_value(value: Any) -> str:
    """0.1.311 export layout: top-level keys stay on their own two-space line (the
    bounded readers and header splices rely on it) and every element of a top-level
    array of objects is one compact line. Same bytes from ``_dump`` and the stream."""
    if _compact_rows(value):
        return "[\n    " + ",\n    ".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in value) + "\n  ]"
    return json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\n  ")


def _render_export(obj: Any) -> str:
    if isinstance(obj, dict) and obj:
        return "{\n  " + ",\n  ".join(json.dumps(str(k), ensure_ascii=False) + ": " + _render_value(v) for k, v in obj.items()) + "\n}\n"
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def _render_export_chunks(obj: Any):
    """``_render_export(obj)`` as a sequence of small strings (same bytes once joined)."""
    if not (isinstance(obj, dict) and obj):
        yield _render_export(obj)
        return
    yield "{\n  "
    for position, (key, value) in enumerate(obj.items()):
        if position:
            yield ",\n  "
        yield json.dumps(str(key), ensure_ascii=False) + ": "
        if _compact_rows(value):
            yield "[\n    "
            for index, row in enumerate(value):
                if index:
                    yield ",\n    "
                yield json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            yield "\n  ]"
        else:
            yield _render_value(value)
    yield "\n}\n"


class _ExportDigest:
    """SHA-256 of an export, raw and with the volatile timestamps blanked, fed line by
    line. The timestamp pattern never spans a newline (JSON escapes them), so blanking
    each line equals ``_volatile_free`` on the whole text."""

    def __init__(self):
        self.raw = hashlib.sha256()
        self.stable = hashlib.sha256()
        self._tail = ""

    def feed(self, text: str) -> None:
        self.raw.update(text.encode("utf-8"))
        text = self._tail + text
        cut = text.rfind("\n") + 1
        self._tail = text[cut:]
        if cut:
            self.stable.update(_volatile_free(text[:cut]).encode("utf-8"))

    def digests(self) -> tuple[str, str]:
        if self._tail:
            self.stable.update(_volatile_free(self._tail).encode("utf-8"))
            self._tail = ""
        return self.raw.hexdigest(), self.stable.hexdigest()


class _ExportDigestBytes:
    """``_ExportDigest`` fed with encoded bytes (0.1.454): the same two digests without
    decoding each part and encoding it again. Lines are cut on ``b"\n"`` (never inside a
    UTF-8 character) and blanked with the bytes form of the same pattern."""

    __slots__ = ("raw", "stable", "_pending")

    def __init__(self):
        self.raw = hashlib.sha256()
        self.stable = hashlib.sha256()
        self._pending: list[bytes] = []

    def feed(self, data: bytes) -> None:
        self.raw.update(data)
        cut = data.rfind(b"\n") + 1
        if not cut:
            # No end of line yet: keep the part (joined once, never copied per part).
            self._pending.append(bytes(data))
            return
        if self._pending:
            self._pending.append(bytes(data[:cut]))
            head = b"".join(self._pending)
            self._pending = []
        else:
            head = data[:cut]
        self.stable.update(_volatile_free_bytes(head))
        if cut < len(data):
            self._pending.append(bytes(data[cut:]))

    def digests(self) -> tuple[str, str]:
        if self._pending:
            self.stable.update(_volatile_free_bytes(b"".join(self._pending)))
            self._pending = []
        return self.raw.hexdigest(), self.stable.hexdigest()


def _volatile_free_bytes(data: bytes) -> bytes:
    return _VOLATILE_JSON_BYTES_RE.sub(rb'\1""', data)


# 0.1.454: digests of the exports last written or read, by path, with the identity of the file
# they belong to (device, inode, size, modification time). Deciding whether an export changed
# needs the digests of the file it would replace; each rebuild read every unchanged export back
# in full (catalog.json, its durable copy and the index alone are about 1.3 GB). The file is
# read again whenever one of these four values differs. Only an optimisation: any error here
# reads the file as before.
_DIGEST_SIDECAR_LOCK = threading.Lock()
# A file whose modification time is this close to the moment its digests were recorded could
# still be rewritten in place within the same clock tick: such an entry is not trusted.
_DIGEST_RACY_NS = 100_000_000


def _digest_sidecar_path() -> Path:
    return ROOT / "data" / "catalog-integrity" / "export-digests.json"


def _digest_key(path: Path) -> str:
    absolute = os.path.abspath(str(path))
    root = os.path.abspath(str(ROOT))
    if absolute.startswith(root + os.sep):
        return absolute[len(root) + 1:]
    return absolute


def _read_digest_sidecar() -> dict[str, Any]:
    try:
        value = json.loads(_digest_sidecar_path().read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _stored_digests(path: Path, stat: os.stat_result) -> tuple[str, str] | None:
    try:
        entry = _read_digest_sidecar().get(_digest_key(path))
        if not isinstance(entry, dict):
            return None
        if (entry.get("dev"), entry.get("ino"), entry.get("size"), entry.get("mtime_ns")) != (
                stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns):
            return None
        if int(entry.get("recorded_ns") or 0) - int(stat.st_mtime_ns) < _DIGEST_RACY_NS:
            return None
        raw, stable = entry.get("raw"), entry.get("stable")
        if isinstance(raw, str) and isinstance(stable, str) and len(raw) == 64 and len(stable) == 64:
            return raw, stable
    except Exception:
        pass
    return None


def _store_digests(path: Path, stat: os.stat_result, digests: tuple[str, str]) -> None:
    """Remember the digests of ``path`` as the file whose identity is ``stat`` (the temporary
    file before its rename keeps its inode and modification time). Never raises."""
    try:
        with _DIGEST_SIDECAR_LOCK:
            entries = _read_digest_sidecar()
            entries[_digest_key(path)] = {
                "dev": stat.st_dev, "ino": stat.st_ino, "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns, "recorded_ns": time.time_ns(),
                "raw": digests[0], "stable": digests[1],
            }
            root = os.path.abspath(str(ROOT))
            for key in list(entries):
                target = key if os.path.isabs(key) else os.path.join(root, key)
                if not os.path.exists(target):
                    entries.pop(key, None)
            target = _digest_sidecar_path()
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(entries, fh, sort_keys=True)
                os.replace(tmp_name, target)
            except BaseException:
                _discard_temp(tmp_name)
                raise
    except Exception:
        pass


def _file_digests(path: Path) -> tuple[str, str]:
    """Digests of an existing export: kept ones when the file is the one they were recorded
    for, else read (and kept when the file did not change while it was read)."""
    with path.open("rb") as fh:
        before = os.fstat(fh.fileno())
        kept = _stored_digests(path, before)
        if kept is not None:
            return kept
        digest = _ExportDigestBytes()
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.feed(chunk)
        result = digest.digests()
        after = os.fstat(fh.fileno())
    if (before.st_ino, before.st_size, before.st_mtime_ns) == (after.st_ino, after.st_size, after.st_mtime_ns):
        _store_digests(path, after, result)
    return result


def _remember_committed(path: Path, stat: os.stat_result | None, digests: tuple[str, str]) -> None:
    if stat is not None:
        _store_digests(path, stat, digests)


def _temp_stat(name) -> os.stat_result | None:
    try:
        return os.stat(str(name))
    except OSError:
        return None


# 0.1.384: legacy (non-indented) exports are still compared semantically, but only when
# they are small enough to parse; a large one is simply rewritten in the current layout.
_LEGACY_SEMANTIC_COMPARE_MAX_BYTES = 32 * 1024 * 1024


def _dump_unfiltered(path: Path, obj: Any) -> bool:
    """Atomically write only when semantic content changed.

    generatedAt/scraped_at are intentionally ignored for rewrite decisions. This keeps
    identical exports byte-stable and prevents useless Gitea/GitHub commits.

    0.1.384: the export is rendered chunk by chunk straight into the temporary file and
    compared by digest with the old file read line by line. Rendering the whole text,
    reading the old file and blanking both held about four copies of a 216 MB manifest
    at once: +3.7 GiB for Game PC ISO, and the kernel killed the server on
    27 November 2026 at 02:50 UTC.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = _ExportDigestBytes()

    def parts():
        for chunk in _render_export_chunks(obj):
            data = chunk.encode("utf-8")
            digest.feed(data)
            yield data

    tmp_name = _write_temp(path, parts(), sync=False)
    try:
        new_raw, new_stable = digest.digests()
        if path.exists():
            try:
                old_raw, old_stable = _file_digests(path)
                if old_raw == new_raw or old_stable == new_stable:
                    _discard_temp(tmp_name)
                    return False
                with path.open("rb") as fh:
                    indented = fh.read(4) == b'{\n  "'
                if not indented and path.stat().st_size <= _LEGACY_SEMANTIC_COMPARE_MAX_BYTES:
                    old = json.loads(path.read_text(encoding="utf-8"))
                    if _json_semantic(old) == _json_semantic(obj):
                        _discard_temp(tmp_name)
                        return False
            except Exception:
                pass
        _fsync_file(tmp_name)
        committed = _temp_stat(tmp_name)
        _commit_temp(tmp_name, path)
        _remember_committed(path, committed, (new_raw, new_stable))
        return True
    except BaseException:
        _discard_temp(tmp_name)
        raise


def _dump(path: Path, obj: Any) -> bool:
    from app.services import link_health
    public=EXPORTS in path.parents
    before=link_health.revision() if public else '0'
    # 0.1.445: remember which URLs the filter looked at (the export's link scope).
    scope=None
    if public and before!='0':
        scope=link_health.ScopeCollector();scope.add_document(obj)
    changed=_dump_unfiltered(path,link_health.export_document(obj) if public else obj)
    if public and before!='0' and before==link_health.revision():
        target='exports/'+str(path.relative_to(EXPORTS))
        link_health.mark_exports(before,[target],scopes={target:scope})
    return changed


_VOLATILE_JSON_RE = re.compile(r'("(?:generatedAt|scraped_at)": ?)"(?:[^"\\]|\\.)*"')


def _volatile_free(text: str) -> str:
    return _VOLATILE_JSON_RE.sub(r'\1""', text)


def _target_mode(path: Path) -> int:
    try:
        return path.stat().st_mode & 0o777
    except OSError:
        return 0o644


def _atomic_write_text(path: Path, text: str) -> None:
    """Durable atomic replace: unique temp file, fsync, then rename.

    The previous fixed ``<name>.tmp`` + replace without fsync could leave a truncated
    catalogue after a power cut (ext4 delayed allocation), and two writers of the same
    path could clobber each other's temp file.
    """
    _atomic_write_parts(path, (text.encode("utf-8"),))


def _write_temp(path: Path, parts, *, sync: bool = True) -> str:
    """Write byte parts to a durable temporary file next to ``path``; return its name.

    ``sync=False`` (0.1.445) leaves the fsync to the caller, done only when the file is
    really committed: an unchanged export is unlinked before its pages are forced to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        # mkstemp creates 0600 files; keep the historical world-readable mode (or the
        # mode of the file being replaced) so reverse proxies/other containers that
        # serve exports/ keep working.
        os.fchmod(fd, _target_mode(path))
        with os.fdopen(fd, "wb") as fh:
            for part in parts:
                fh.write(part)
            fh.flush()
            if sync:
                os.fsync(fh.fileno())
    except BaseException:
        _discard_temp(tmp_name)
        raise
    return tmp_name


def _fsync_file(name) -> None:
    fd = os.open(str(name), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _discard_temp(tmp_name: str) -> None:
    try:
        os.unlink(tmp_name)
    except OSError:
        pass


def _atomic_write_parts(path: Path, parts) -> None:
    """``_atomic_write_text`` for pre-encoded byte parts (memoryviews avoid copies)."""
    _commit_temp(_write_temp(path, parts), path)


def _commit_temp(tmp_name: str, path: Path) -> None:
    """Atomically move a temporary file written by ``_write_temp`` over ``path``."""
    try:
        os.replace(tmp_name, path)
        # fsync(file) makes the bytes durable; fsync(parent) makes the rename itself
        # durable across a sudden power loss. Ignore filesystems/platforms that do not
        # support syncing directory descriptors.
        try:
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            dir_fd = os.open(str(path.parent), flags)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class _StreamJsonArray:
    """Marker for an array whose rows must be serialized one at a time."""

    __slots__ = ("rows", "scope")

    def __init__(self, rows, scope=None):
        self.rows = rows
        # 0.1.445: URLs seen by the link filter of a public array (None: not filtered).
        self.scope = scope


def _stream_array(rows, *, quality=True):
    if quality:
        from app.services.link_health import ScopeCollector, export_row
        scope = ScopeCollector()

        def filtered(rows=rows):
            for row in rows:
                scope.add_row(row)
                value = export_row(row)
                if value is not None or row is None:
                    yield value
        return _StreamJsonArray(filtered(), scope)
    return _StreamJsonArray(rows)


class _Deferred:
    """Field value computed when the writer reaches it (after the arrays before it)."""

    __slots__ = ("fn",)

    def __init__(self, fn):
        self.fn = fn


_OMIT = object()


def _catalog_admin_overrides() -> tuple[dict[str, dict[str, Any]], Any]:
    """Artwork overrides saved from the Identity UI, keyed like catalog_admin groups."""
    try:
        from app.services import catalog_admin
        raw = catalog_admin._load_overrides()
    except Exception:
        return {}, None
    games = raw.get("games") if isinstance(raw.get("games"), dict) else {}
    usable = {
        str(key): entry["artwork"] for key, entry in games.items()
        if isinstance(entry, dict) and isinstance(entry.get("artwork"), dict) and entry.get("artwork")
    }
    return usable, raw.get("updated_at")


def _with_admin_overrides(rows, overrides: dict[str, dict[str, Any]], counts: dict[str, int], key: str):
    """Apply Identity-UI artwork overrides to rows on their way to an export.

    v0.1.186: the overrides used to be re-applied *after* the build by re-parsing the
    exported and durable catalogues and the index (several full ``json.loads`` of a
    100-400 MiB file on every rebuild of an instance with at least one override),
    and the media registry was fed the rows *before* the overrides, so GameDeck's media
    service kept serving the original cover the user had replaced.
    """
    if not overrides:
        yield from rows
        return
    from app.services.catalog_admin import _group_key, _merge_artwork
    for row in rows:
        if isinstance(row, dict):
            art = overrides.get(_group_key(row))
            if art:
                _merge_artwork(row, art)
                counts[key] = counts.get(key, 0) + 1
        yield row


def _iter_indented_object(fields: list[tuple[str, Any]]):
    """Yield ``json.dumps(dict(fields), indent=2, ensure_ascii=False) + "\n"`` in parts.

    ``json`` indentation is compositional: a nested value renders exactly like the same
    value dumped on its own, with every structural newline shifted by the parent's
    indentation (string newlines are always escaped). Rows of a ``_StreamJsonArray`` are
    therefore encoded one at a time and the bytes match the in-memory ``_dump`` writer.
    """
    if not fields:
        yield b"{}\n"
        return
    first_field = True
    any_field = False
    for key, value in fields:
        if isinstance(value, _Deferred):
            value = value.fn()
            if value is _OMIT:
                continue
        yield b"{\n  " if first_field else b",\n  "
        first_field = False
        any_field = True
        yield json.dumps(str(key), ensure_ascii=False).encode("utf-8") + b": "
        if isinstance(value, _StreamJsonArray):
            first_row = True
            for row in value.rows:
                # 0.1.311: one compact line per row (see _render_value).
                text = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                yield (b"[\n    " if first_row else b",\n    ") + text.encode("utf-8")
                first_row = False
                del text, row
            yield b"[]" if first_row else b"\n  ]"
        else:
            yield _render_value(value).encode("utf-8")
    yield b"\n}\n" if any_field else b"{}\n"


_VOLATILE_JSON_BYTES_RE = re.compile(rb'("(?:generatedAt|scraped_at)": ?)"(?:[^"\\]|\\.)*"')


def _same_export_ignoring_volatile(old: Path, new: Path) -> bool:
    """Streaming equivalent of ``_dump``'s byte / timestamp-free comparison."""
    if _files_equal(old, new):
        return True
    try:
        with old.open("rb") as a, new.open("rb") as b:
            for left, right in zip_longest(a, b):
                if left == right:
                    continue
                if left is None or right is None:
                    return False
                if _VOLATILE_JSON_BYTES_RE.sub(rb'\1""', left) != _VOLATILE_JSON_BYTES_RE.sub(rb'\1""', right):
                    return False
        return True
    except OSError:
        return False


def _atomic_stream_json_object_unfiltered(path: Path, fields: list[tuple[str, Any]], *, before_replace=None) -> bool:
    """Atomically serialize a top-level JSON object without materializing large arrays.

    Each ``_StreamJsonArray`` value is consumed row-by-row, keeping peak RAM bounded to
    one encoded item.  Other fields are expected to be small metadata blocks.

    v0.1.186: the output is byte-identical to ``_dump`` (``indent=2``). 0.1.184/0.1.185
    wrote compact JSON here, which every bounded reader keyed on the two-space
    top-level layout (sourceState splice, results summary) could not parse, so each
    finished scan fell back to a full parse of the 100-400 MiB catalogue; and every
    rebuild rewrote all exports with a new ``generatedAt``, so an unchanged catalogue
    was republished (and re-synced by GameDeck) after every scan. As with ``_dump``,
    an export identical except for ``generatedAt``/``scraped_at`` is left untouched;
    the return value tells whether the file changed.
    """
    return _stream_parts_to_export(path, _iter_indented_object(fields), before_replace=before_replace)


def _stream_parts_to_export(path: Path, parts, *, before_replace=None) -> bool:
    """Write encoded parts to a temporary file and keep it only when the export changed.

    0.1.445: the new bytes are hashed while they are written and compared with one read
    of the old file (the previous check read both files up to twice), and the temporary
    file is synced only when it replaces the export: an unchanged export is unlinked
    before its pages are forced to disk. Same decision as ``_same_export_ignoring_volatile``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, _target_mode(path))
        digest = _ExportDigestBytes()
        with os.fdopen(fd, "wb", buffering=1024 * 1024) as fh:
            for part in parts:
                fh.write(part)
                digest.feed(part)
            fh.flush()
        tmp = Path(tmp_name)
        new_raw, new_stable = digest.digests()
        if path.exists():
            try:
                old_raw, old_stable = _file_digests(path)
            except (OSError, ValueError):
                old_raw = old_stable = None
            if old_raw == new_raw or old_stable == new_stable:
                tmp.unlink(missing_ok=True)
                return False
        _fsync_file(tmp_name)
        if before_replace is not None:
            # Called with the complete new file, before it replaces the export.
            before_replace(tmp)
        committed = _temp_stat(tmp_name)
        os.replace(tmp_name, path)
        _remember_committed(path, committed, (new_raw, new_stable))
        try:
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            dir_fd = os.open(str(path.parent), flags)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
        return True
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _split_indented_object(head: list[tuple[str, Any]], tail: list[tuple[str, Any]]):
    """Bytes before and after an ``items`` array, exactly as ``_iter_indented_object``
    writes ``head + [("items", rows)] + tail``. ``tail`` is rendered when called (its
    deferred values read counters filled by the rows)."""
    if not head:
        raise ValueError("head fields required")
    rendered = b"".join(_iter_indented_object(head))
    prefix = rendered[:-len(b"\n}\n")] + b",\n  " + json.dumps("items").encode("utf-8") + b": "

    def suffix() -> bytes:
        marker = b'{\n  "_": 0'
        text = b"".join(_iter_indented_object([("_", 0)] + list(tail)))
        if not text.startswith(marker):
            raise ValueError("unexpected object layout")
        return text[len(marker):]

    return prefix, suffix


def _write_catalog_and_durable(public_path: Path, durable_path: Path, head, rows, *, public_tail, durable_tail):
    """Write the public catalogue (link-filtered) and the durable catalogue (every link)
    from one pass over ``rows``; same bytes as two ``_atomic_stream_json_object`` calls
    with the same rows, ``quality=True`` for the public file and ``quality=False`` for
    the durable one. Returns ``(public_changed, durable_changed)``."""
    from app.services import link_health
    before = link_health.revision()
    public_prefix, public_suffix = _split_indented_object(head, public_tail)
    durable_prefix, durable_suffix = _split_indented_object(head, durable_tail)
    state = {"public": True, "durable": True}
    # 0.1.445: the public file's link scope, the URLs its filter looks at (as
    # ``_stream_array`` collects for a public array).
    scope = link_health.ScopeCollector() if before != '0' else None

    def row_texts():
        for row in rows:
            text = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if scope is not None:
                scope.add_row(row)
            value = link_health.export_row(row)
            if value is None and row is not None:
                yield text, None
            elif value is row:
                yield text, text
            else:
                yield text, json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    # One generator drives both files: each row is written to the durable temp file as
    # it is produced, its public text goes to the public temp file right after.
    public_tmp = _TempExport(public_path)
    durable_tmp = None
    try:
        # Created inside the try: a failing mkstemp/fchmod in data/unified must not leave
        # the public temp file behind in exports/unified.
        durable_tmp = _TempExport(durable_path)
        public_tmp.write(public_prefix)
        durable_tmp.write(durable_prefix)
        for durable_text, public_text in row_texts():
            durable_tmp.write((b"[\n    " if state["durable"] else b",\n    ") + durable_text)
            state["durable"] = False
            if public_text is not None:
                public_tmp.write((b"[\n    " if state["public"] else b",\n    ") + public_text)
                state["public"] = False
        durable_tmp.write(b"[]" if state["durable"] else b"\n  ]")
        public_tmp.write(b"[]" if state["public"] else b"\n  ]")
        public_tmp.write(public_suffix())
        durable_tmp.write(durable_suffix())
        public_changed = public_tmp.commit()
        durable_changed = durable_tmp.commit()
    finally:
        public_tmp.discard()
        if durable_tmp is not None:
            durable_tmp.discard()
    if before != '0' and before == link_health.revision():
        target = 'exports/' + str(public_path.relative_to(EXPORTS))
        link_health.mark_exports(before, [target], scopes={target: scope})
    return public_changed, durable_changed


# 0.1.445: the one-pass catalogue export keeps both temporary files (public and
# durable) on disk until both are committed, where the two-pass export needed only the
# larger of the two. Margin applied to the previous sizes (the next catalogue can be
# bigger) and free space left untouched before choosing the one-pass export.
_ONE_PASS_GROWTH = 1.25
_ONE_PASS_HEADROOM = 512 * 1024 * 1024


def _one_pass_export_fits(public_path: Path, durable_path: Path) -> bool:
    """True when the disk(s) can hold both temporary catalogue files at once.

    The need is estimated from the current files (``_ONE_PASS_GROWTH`` times their size);
    with no previous file there is nothing to estimate and the catalogue is small, so the
    one-pass export is kept. Any reading error also keeps it (same as before the check)."""
    try:
        need: dict[int, int] = {}
        free: dict[int, int] = {}
        for path in (public_path, durable_path):
            directory = path.parent
            directory.mkdir(parents=True, exist_ok=True)
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                size = 0
            device = directory.stat().st_dev
            need[device] = need.get(device, 0) + int(size * _ONE_PASS_GROWTH)
            if device not in free:
                stat = os.statvfs(directory)
                free[device] = stat.f_bavail * stat.f_frsize
        return all(free[device] >= amount + _ONE_PASS_HEADROOM for device, amount in need.items() if amount)
    except OSError:
        return True


def _log_export_disk_fallback(path: Path) -> None:
    print(f"[GameSourceHub] exports: little free disk space near {path.parent}, "
          "catalogue and durable copy written one after the other", flush=True)


class _TempExport:
    """Temporary export file written in parts, hashed as it goes, kept only when changed
    (the same decision as ``_stream_parts_to_export``)."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, self.name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
        try:
            os.fchmod(fd, _target_mode(path))
            self.fh = os.fdopen(fd, "wb", buffering=1024 * 1024)
        except BaseException:
            os.close(fd)
            _discard_temp(self.name)
            raise
        self.digest = _ExportDigestBytes()

    def write(self, part: bytes) -> None:
        self.fh.write(part)
        self.digest.feed(part)

    def commit(self) -> bool:
        self.fh.close()
        new_raw, new_stable = self.digest.digests()
        if self.path.exists():
            try:
                old_raw, old_stable = _file_digests(self.path)
            except (OSError, ValueError):
                old_raw = old_stable = None
            if old_raw == new_raw or old_stable == new_stable:
                return False
        _fsync_file(self.name)
        committed = _temp_stat(self.name)
        _commit_temp(self.name, self.path)
        self.name = None
        _remember_committed(self.path, committed, (new_raw, new_stable))
        return True

    def discard(self) -> None:
        if not self.fh.closed:
            self.fh.close()
        if self.name:
            _discard_temp(self.name)
            self.name = None


def _atomic_stream_json_object(path: Path, fields, *, before_replace=None) -> bool:
    """``fields`` may be a generator (0.1.445: the link refresh yields a twin's trailer
    only once its rows are read)."""
    from app.services import link_health
    public=EXPORTS in path.parents
    before=link_health.revision() if public else '0'
    arrays=[]
    # Only the streamed arrays go through the link filter; the export's scope is theirs.
    scope=link_health.ScopeCollector() if public and before!='0' else None

    def tracked():
        for key, value in fields:
            if isinstance(value, _StreamJsonArray):
                arrays.append(value)
            yield key, value
    changed=_atomic_stream_json_object_unfiltered(path,tracked(),before_replace=before_replace)
    if public and before!='0' and before==link_health.revision():
        for array in arrays:
            if array.scope is None:
                scope=None
                break
            scope.merge(array.scope)
        target='exports/'+str(path.relative_to(EXPORTS))
        link_health.mark_exports(before,[target],scopes={target:scope})
    return changed


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """Atomically copy one already serialized export without loading it into RAM."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=dst.name + ".", suffix=".tmp", dir=str(dst.parent))
    try:
        os.fchmod(fd, _target_mode(dst))
        with src.open("rb") as inp, os.fdopen(fd, "wb") as out:
            while True:
                chunk = inp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp_name, dst)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _rss_mib() -> float | None:
    """Best-effort resident-memory reading for diagnostics/progress on Linux."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024.0, 1)
    except Exception:
        pass
    return None


def _use_low_memory_exports(item_count: int) -> bool:
    """Enable streaming exports for catalogues large enough to be OOM-prone."""
    raw = str(os.getenv("GSH_LOW_MEMORY_EXPORT_MIN_ITEMS", "8000") or "8000").strip()
    try:
        threshold = max(0, int(raw))
    except ValueError:
        threshold = 8000
    return threshold == 0 or int(item_count) >= threshold


def _rehydrate_source_exports(slug: str, source_name: str, manifest: dict[str, Any], items: list[CatalogItem],
                              *, only_if_current: bool = False) -> bool:
    """Restore per-source exports only when they are missing or the manifest changed.

    ``build_unified`` runs after every source batch and identity reindex.  Before
    v0.1.138 it rebuilt two full Hydra payloads for *every* source on every unified
    pass, even though those files had already been emitted by ``export_source``.
    Large providers (10k+ releases) paid the list/dict/JSON allocation cost repeatedly.

    The manifest is the cheap change detector.  When it is semantically unchanged and
    both Hydra files exist, there is nothing to rehydrate.  State restore / deployment
    recovery still works: a missing or changed manifest regenerates the derivatives.
    """
    manifest_path = EXPORTS / "manifest" / f"{slug}.json"
    hydra_path = EXPORTS / "hydra" / f"{slug}.json"
    enriched_path = EXPORTS / "hydra-enriched" / f"{slug}.json"
    # 0.1.379: when no input of these three files changed since they were last written,
    # do not render them again only to find them identical. Rendering and comparing the
    # 160-200 MB manifests of FitGirl and gamepciso cost about +0.9 GiB each at every
    # PC rebuild.
    stamp = _rehydrate_stamp(slug)
    stamps = _rehydrate_stamps()
    # 0.1.445: the link-health revision left the stamp. A link change re-renders a source
    # only when one of its own three exports is affected (their link scope), instead of
    # every source after any change anywhere.
    if stamp is not None and _same_rehydrate_stamp(stamps.get(slug), stamp) and _source_exports_current(slug):
        return True
    if only_if_current:
        # 0.1.454: the caller read only the releases (``_ParallelManifestLoader``), not the
        # manifest to write: it reads the source again and calls back without this flag.
        return False
    manifest_changed = _dump(manifest_path, manifest)
    if manifest_changed or not hydra_path.is_file() or not _source_export_current(hydra_path):
        _dump(hydra_path, {
            "name": source_name,
            "downloads": [x.hydra_dict(False) for x in items],
        })
    if manifest_changed or not enriched_path.is_file() or not _source_export_current(enriched_path):
        _dump(enriched_path, {
            "name": f"{source_name} (enriched)",
            "downloads": [x.hydra_dict(True) for x in items],
        })
    after = _rehydrate_stamp(slug)
    if after is not None:
        stamps[slug] = after
        _save_rehydrate_stamps(stamps)
    return True


def refresh_source_exports(slug: str) -> bool:
    """0.1.445: render one source's public exports again, exactly as a build's load phase
    does (link refresh: only the sources whose own links changed)."""
    chosen_items, raw = _read_old(slug)
    if raw is None:
        return False
    clean = dict(raw)
    clean.pop("_snapshot_provenance", None)
    _rehydrate_source_exports(str(slug), str(clean.get("sourceName") or slug), clean, chosen_items)
    return True


def _unified_twin(name: str) -> Path:
    """0.1.445: unfiltered copy of a unified Hydra list, kept next to the durable catalogue.
    A link change re-filters the public list from it instead of rebuilding the catalogue."""
    return DURABLE_UNIFIED.parent / name


def _refilter_unified_hydra(name: str) -> bool:
    from app.services.link_refresh import refilter_twin
    return refilter_twin(_unified_twin(name), EXPORTS / "unified" / name)


def _write_unified_hydra(name: str, fields: list[tuple[str, Any]]) -> bool:
    """Write the unfiltered twin, then the public list as its link filter (the same code as
    the link refresh, so both always agree)."""
    _atomic_stream_json_object_unfiltered(_unified_twin(name), fields)
    return _refilter_unified_hydra(name)


def _rehydrate_paths(slug: str) -> list[Path]:
    return [EXPORTS / "manifest" / f"{slug}.json", STATE_MANIFESTS / f"{slug}.json", COMPLETE_MANIFESTS / f"{slug}.json",
            EXPORTS / "hydra" / f"{slug}.json", EXPORTS / "hydra-enriched" / f"{slug}.json"]


def _source_export_current(path: Path) -> bool:
    from app.services import link_health
    try:
        return link_health.exports_current('exports/' + str(path.relative_to(EXPORTS)), exact=True)
    except Exception:
        return False


def _source_exports_current(slug: str) -> bool:
    return all(_source_export_current(p) for p in _rehydrate_paths(slug) if EXPORTS in p.parents)


def _same_rehydrate_stamp(saved: Any, stamp: dict[str, Any]) -> bool:
    """Stamps saved before 0.1.445 also carried the link-health revision: ignore it."""
    if not isinstance(saved, dict):
        return False
    return {k: v for k, v in saved.items() if k != "link"} == stamp


def _rehydrate_stamp(slug: str) -> dict[str, Any] | None:
    """Everything the three derived files of a source depend on: the three manifest
    candidates, the derived files themselves and the code version (it renders them).
    Their link filter is checked apart (``_source_exports_current``, 0.1.445)."""
    from app import __version__
    files = []
    for path in _rehydrate_paths(slug):
        try:
            stat = path.stat()
        except OSError:
            files.append(None)
            continue
        files.append([stat.st_size, stat.st_mtime_ns])
    if files[3] is None or files[4] is None or files[0] is None:
        return None
    return {"version": __version__, "files": files}


def _rehydrate_stamps_path() -> Path:
    return ROOT / "data" / "catalog-integrity" / "rehydrate-stamps.json"


def _rehydrate_stamps() -> dict[str, Any]:
    try:
        value = json.loads(_rehydrate_stamps_path().read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_rehydrate_stamps(stamps: dict[str, Any]) -> None:
    try:
        _atomic_write_text(_rehydrate_stamps_path(), json.dumps(stamps, sort_keys=True))
    except OSError:
        pass  # only an optimisation: the next pass compares the files again


_MANIFEST_END = re.compile(rb"\n  \]\n\}\s*$")


def _load_manifest_document(path: Path) -> Any:
    """The same document as ``json.loads(path.read_text())``, without the whole text in memory.

    0.1.423: the largest source manifests (Game PC ISO 206 MB, FitGirl 161 MB) hold characters
    outside Latin-1, so reading one made a single string of 4 bytes per character (824 MB for
    Game PC ISO) before parsing it, on top of the releases already loaded: the highest point
    of the PC rebuild. The manifests are written with the release array as their last top-level
    key; that array is parsed one release at a time. Any other layout (a key after the array,
    a header that does not parse, an older format) is read the previous way.
    """
    try:
        from app.services.catalog_audit import iter_catalog_items
        header, rows = iter_catalog_items(path, validate_tail=True)
        if not header or "items" in header or header.get("schema") != "gamesourcehub-manifest-v1":
            raise ValueError("unexpected manifest header")
        with path.open("rb") as handle:
            handle.seek(max(0, path.stat().st_size - 64))
            if not _MANIFEST_END.search(handle.read()):
                raise ValueError("release array is not the last key")
        document = dict(header)
        document["items"] = list(rows)
        return document
    except Exception:
        return json.loads(path.read_text(encoding="utf-8"))


def _read_old(slug: str) -> tuple[list[CatalogItem], dict[str, Any] | None]:
    """Read the safest known published snapshot for a source.

    A partial incremental result must never outrank a previously complete snapshot.
    The immutable complete store under data/ survives source-code/exports replacement,
    while the current durable store keeps useful partial state when no full snapshot has
    ever been created.
    """
    # Parse the three candidates but materialize CatalogItems only for the winner.
    # v0.1.119 built every item of every candidate (3x the work) and then discarded
    # two of them. Selection semantics are unchanged: a candidate whose items cannot
    # be materialized is dropped and the next best one is tried.
    candidates = [
        _raw_manifest_candidate(EXPORTS / "manifest" / f"{slug}.json", "exports_manifest"),
        _raw_manifest_candidate(STATE_MANIFESTS / f"{slug}.json", "durable_current"),
        _raw_manifest_candidate(COMPLETE_MANIFESTS / f"{slug}.json", "durable_complete"),
    ]
    candidates = [x for x in candidates if x is not None]
    # Current/exports snapshots can contain newly merged delta rows. Prefer the
    # largest complete view; on equal size prefer durable_current, then export,
    # then the immutable fallback. Without a trusted full snapshot, preserve the
    # largest partial view.
    order = {"durable_current": 3, "exports_manifest": 2, "durable_complete": 1}
    while candidates:
        complete = [x for x in candidates if x["complete"]]
        chosen = max(complete or candidates, key=lambda x: (x["count"], order.get(x["provenance"], 0)))
        try:
            raw = chosen.get("raw")
            if raw is None:
                raw = _load_manifest_document(Path(chosen["path"]))
                chosen["raw"] = raw
            rows = raw.get("items", []) if isinstance(raw, dict) else []
            items = [item_from_manifest_dict(x) for x in rows]
        except Exception:
            candidates.remove(chosen)
            continue
        # Header metadata is a fast selection hint. If a hand-edited/legacy file has
        # an inconsistent published_items count, update it from the parsed winner and
        # re-run selection so the old "largest safe snapshot" semantics stay exact.
        actual_count = len(items)
        if actual_count != int(chosen.get("count") or 0):
            chosen["count"] = actual_count
            continue
        raw = dict(raw or {})
        raw["_snapshot_provenance"] = chosen["provenance"]
        return items, raw
    return [], None


def _pc_load_workers(sources: int) -> int:
    """Worker processes building the releases of the PC sources (0.1.454).

    ``GSH_PC_LOAD_WORKERS``: 0 keeps the sequential load of earlier versions; unset, at most
    four, never more than the processors or the sources. Tests load sequentially unless the
    variable is set."""
    raw = os.getenv("GSH_PC_LOAD_WORKERS")
    if raw is None and os.getenv("PYTEST_CURRENT_TEST"):
        return 0
    if not _spawn_can_start():
        return 0
    if raw is not None and str(raw).strip() != "":
        try:
            wanted = int(str(raw).strip())
        except ValueError:
            wanted = 0
    else:
        wanted = 4
    return max(0, min(wanted, os.cpu_count() or 1, sources))


def _spawn_can_start() -> bool:
    """A ``spawn`` worker first loads the main module of this process again (as
    ``__mp_main__``) when it was started from a file: a main « file » that does not exist
    (a script read from standard input) would make every worker fail at once."""
    import sys
    main = sys.modules.get("__main__")
    if main is None or getattr(main, "__spec__", None) is not None:
        return True
    path = getattr(main, "__file__", None)
    return path is None or os.path.isfile(path)


class _ParallelManifestLoader:
    """Build the releases of several sources in worker processes, consumed in source order.

    Only a source whose snapshot ``_read_old`` would choose from the manifest headers and whose
    exports are up to date (``_rehydrate_source_exports`` would do nothing) is sent to a worker:
    its manifest needs no rewriting, only its releases. Its header and releases come back from
    the worker. Any other source, a worker error, a release count that differs from the header,
    or a stamp that changed since the job was sent: the source is read here as before. The
    pool starts its workers with ``spawn`` (nothing of this process is copied), one job per
    worker process (its memory goes back to the system when the job ends)."""

    def __init__(self, slugs: list[str], *, workers: int | None = None):
        self._jobs: dict[str, tuple[Any, dict[str, Any], dict[str, Any]]] = {}
        self._pool = None
        if (workers if workers is not None else _pc_load_workers(len(slugs))) <= 0:
            return  # sequential load: nothing to plan
        eligible: list[tuple[int, str, dict[str, Any], dict[str, Any]]] = []
        for slug in slugs:
            try:
                plan = self._plan(slug)
            except Exception:
                plan = None
            if plan is not None:
                eligible.append((plan[0], slug, plan[1], plan[2]))
        count = _pc_load_workers(len(eligible)) if workers is None else max(0, min(workers, len(eligible)))
        if count <= 0 or not eligible:
            return
        import concurrent.futures
        import multiprocessing
        from app.catalog import materialise_manifest
        try:
            self._pool = concurrent.futures.ProcessPoolExecutor(
                max_workers=count, mp_context=multiprocessing.get_context("spawn"), max_tasks_per_child=1)
            # Largest first: the longest jobs start at once, the small ones fill the gaps.
            for _size, slug, chosen, stamp in sorted(eligible, key=lambda row: (-row[0], row[1])):
                self._jobs[slug] = (self._pool.submit(materialise_manifest, str(chosen["path"])), chosen, stamp)
        except Exception:
            self.close()

    @staticmethod
    def _plan(slug: str) -> tuple[int, dict[str, Any], dict[str, Any]] | None:
        stamp = _rehydrate_stamp(slug)
        if stamp is None or not _same_rehydrate_stamp(_rehydrate_stamps().get(slug), stamp):
            return None
        if not _source_exports_current(slug):
            return None
        candidates = [
            _raw_manifest_candidate(EXPORTS / "manifest" / f"{slug}.json", "exports_manifest"),
            _raw_manifest_candidate(STATE_MANIFESTS / f"{slug}.json", "durable_current"),
            _raw_manifest_candidate(COMPLETE_MANIFESTS / f"{slug}.json", "durable_complete"),
        ]
        candidates = [x for x in candidates if x is not None]
        if not candidates or any(x.get("raw") is not None for x in candidates):
            return None  # a legacy manifest without a readable header: read here
        order = {"durable_current": 3, "exports_manifest": 2, "durable_complete": 1}
        complete = [x for x in candidates if x["complete"]]
        chosen = max(complete or candidates, key=lambda x: (x["count"], order.get(x["provenance"], 0)))
        return Path(chosen["path"]).stat().st_size, chosen, stamp

    def take(self, slug: str) -> tuple[list[CatalogItem], dict[str, Any] | None, bool]:
        """``(releases, manifest without its releases, True)`` from a worker, else ``_read_old``."""
        job = self._jobs.pop(slug, None)
        if job is not None:
            future, chosen, stamp = job
            try:
                header, items = future.result()
            except Exception:
                header = items = None
            if (isinstance(header, dict) and isinstance(items, list) and len(items) == int(chosen["count"])
                    and _rehydrate_stamp(slug) == stamp):
                raw = dict(header)
                raw["_snapshot_provenance"] = chosen["provenance"]
                return items, raw, True
            del header, items
        items, raw = _read_old(slug)
        return items, raw, False

    def close(self) -> None:
        pool, self._pool = self._pool, None
        jobs, self._jobs = self._jobs, {}
        for future, _chosen, _stamp in jobs.values():
            future.cancel()
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)


def _raw_manifest_candidate(path: Path, provenance: str) -> dict[str, Any] | None:
    if not path.exists():
        return None
    # Current manifests place scan metadata before the potentially multi-megabyte
    # items array. Read only that small prefix to select the safest candidate, then
    # parse/materialize exactly one winner in _read_old(). Legacy/unusual formatting
    # falls back to the full parser, preserving backwards compatibility.
    try:
        with path.open("r", encoding="utf-8") as fh:
            head = fh.read(256 * 1024)
        if '"schema": "gamesourcehub-manifest-v1"' in head or '"schema":"gamesourcehub-manifest-v1"' in head:
            count_match = re.search(r'"published_items"\s*:\s*(\d+)', head)
            complete_match = re.search(r'"baseline_complete"\s*:\s*(true|false)', head, re.I)
            if count_match and complete_match:
                return {
                    "path": path,
                    "raw": None,
                    "complete": complete_match.group(1).lower() == "true",
                    "count": int(count_match.group(1)),
                    "provenance": provenance,
                }
    except Exception:
        pass
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows = raw.get("items", [])
        count = sum(1 for _ in rows)
    except Exception:
        return None
    scan = raw.get("scan") or {}
    return {
        "path": path,
        "raw": raw,
        "complete": scan.get("baseline_complete") is True,
        "count": count,
        "provenance": provenance,
    }

def _baseline_from_headers(slug: str) -> tuple[int, dict[str, Any]] | None:
    """0.1.445: the published count and scan block of the snapshot ``_read_old`` would pick,
    from the manifest headers alone.

    Every PC incremental used to materialise the whole winning manifest (about 0.9 GiB and
    13 s for a 200 MB manifest) only to count it. Returns None when a candidate has no
    readable streamed header (legacy layout): the caller then reads it the previous way."""
    from app.services.catalog_audit import iter_catalog_items
    candidates = []
    for path, provenance in ((EXPORTS / "manifest" / f"{slug}.json", "exports_manifest"),
                             (STATE_MANIFESTS / f"{slug}.json", "durable_current"),
                             (COMPLETE_MANIFESTS / f"{slug}.json", "durable_complete")):
        if not path.exists():
            continue
        try:
            header, _rows = iter_catalog_items(path)
        except (OSError, ValueError):
            return None
        scan = header.get("scan") if isinstance(header, dict) else None
        if header.get("schema") != "gamesourcehub-manifest-v1" or "items" in header or not isinstance(scan, dict):
            return None
        count = scan.get("published_items")
        if type(count) is not int or count < 0 or type(scan.get("baseline_complete")) is not bool:
            return None
        candidates.append({"count": count, "complete": scan["baseline_complete"], "provenance": provenance, "scan": scan})
    if not candidates:
        return 0, {}
    order = {"durable_current": 3, "exports_manifest": 2, "durable_complete": 1}
    complete = [x for x in candidates if x["complete"]]
    chosen = max(complete or candidates, key=lambda x: (x["count"], order.get(x["provenance"], 0)))
    return chosen["count"], chosen["scan"]


def incremental_baseline_status(slug: str, *, min_items: int = 0) -> dict[str, Any]:
    from_headers = _baseline_from_headers(slug)
    if from_headers is not None:
        count, scan = from_headers
    else:
        items, raw = _read_old(slug)
        count = len(items)
        scan = (raw or {}).get("scan") or {}
        del items, raw
    complete = scan.get("baseline_complete")
    if complete is None:
        # Pre-v0.1.23 manifests have no provenance. A conservative size threshold
        # accepts established full snapshots while rejecting tiny recent-only ones.
        usable = count >= max(1, int(min_items or 0))
        provenance = "legacy_count_heuristic" if usable else "legacy_or_missing"
    else:
        usable = bool(complete) and count >= int(min_items or 0)
        provenance = "declared_complete" if complete else "declared_partial"
    return {
        "usable": usable,
        "items": count,
        "min_items": int(min_items or 0),
        "provenance": provenance,
        "scan_mode": scan.get("mode"),
    }


def _matching_rows(entries, wanted: str):
    for entry in entries:
        if isinstance(entry, dict) and str(entry.get("source") or "").strip().casefold() == wanted:
            yield entry


def recover_incremental_baseline_from_unified(slug: str, source_name: str, *, min_items: int = 0) -> dict[str, Any]:
    """Best-effort migration for upgrades that still have a unified catalog.

    Older installs may have lost per-source manifests while retaining
    exports/unified/catalog.json. Recover only when the unified catalog contains
    a plausibly complete number of rows for this exact source; otherwise leave it
    untouched and let the runner bootstrap with a real Full scan.
    """
    paths = [
        (DURABLE_UNIFIED, "durable_unified"),
        (EXPORTS / "unified" / "catalog.json", "exports_unified"),
    ]
    wanted = str(source_name or "").strip().casefold()
    best_items: list[CatalogItem] = []
    best_provenance = None
    invalid_errors: list[str] = []
    for path, provenance in paths:
        if not path.exists():
            continue
        # 0.1.445: stream the releases; only this source's rows are materialised. Both
        # catalogues used to be loaded whole (several GiB at the start of the scan).
        try:
            from app.services.catalog_audit import iter_catalog_items
            _header, entries = iter_catalog_items(path, validate_tail=True)
        except (OSError, ValueError):
            entries = None
        if entries is None:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                invalid_errors.append(f"{provenance}: {exc}")
                continue
            entries = iter(raw.get("items", []) or [])
            del raw
        candidate: list[CatalogItem] = []
        try:
            entry_rows = list(_matching_rows(entries, wanted))
        except Exception as exc:
            invalid_errors.append(f"{provenance}: {exc}")
            continue
        for entry in entry_rows:
            try:
                candidate.append(item_from_manifest_dict(entry))
            except Exception:
                continue
        if len(candidate) > len(best_items):
            best_items = candidate
            best_provenance = provenance

    threshold = max(1, int(min_items or 0))
    items = best_items
    if len(items) < threshold:
        reason = "unified_missing" if not best_provenance and not invalid_errors else "unified_too_small"
        result = {"recovered": False, "items": len(items), "reason": reason, "min_items": threshold}
        if invalid_errors:
            result["errors"] = invalid_errors
        return result

    items, dedupe = merge_duplicate_items(items)
    manifest = {
        "schema": "gamesourcehub-manifest-v1",
        "generatedAt": utc_now(),
        "source": slug,
        "sourceName": source_name,
        "scan": {
            "mode": "recovered",
            "fresh_scanned": 0,
            "baseline_complete": True,
            "recovered_from": "unified_catalog",
            "recovered_from_provenance": best_provenance,
        },
        "stats": {
            "items": len(items),
            "uris": sum(len(x.uris) for x in items),
            "fresh_scanned": 0,
            "new_items": 0,
            "updated_items": 0,
            "removed_items": 0,
            "dedupe": dedupe,
            "quality": metadata_quality(items),
        },
        "items": [x.manifest_dict() for x in items],
    }
    _dump(EXPORTS / "manifest" / f"{slug}.json", manifest)
    _dump(STATE_MANIFESTS / f"{slug}.json", manifest)
    _dump(COMPLETE_MANIFESTS / f"{slug}.json", manifest)
    return {
        "recovered": True, "items": len(items), "reason": "unified_catalog",
        "provenance": best_provenance, "min_items": threshold,
    }


def _item_identity(item: CatalogItem) -> str:
    # A page can legitimately expose several historical versions/releases.  URI
    # identity is therefore stronger than page identity; page+version is only a
    # fallback for metadata-only rows.
    if item.uris:
        return "uri:" + stable_uri_id(item.uris[0].url)
    if item.page_url:
        return "page:" + item.page_url + ":" + str(item.version or item.title or '').casefold()
    return "title:" + item.source.casefold() + ":" + item.title.casefold()


def _signature(item: CatalogItem) -> str:
    data = {
        "source": item.source,
        "title": item.title,
        "page_url": item.page_url,
        "uris": [
            (stable_uri_id(u.url), u.kind, u.size_bytes, u.label, u.package_type, u.requires_existing_game,
             u.install_mode, u.target_version, u.requires_version)
            for u in item.uris
        ],
        "version": item.version,
        "size_bytes": item.size_bytes,
        "multiplayer": item.multiplayer,
        "coop": item.coop,
        "language_count": item.language_count,
        "languages": item.languages,
        "multi_language": item.multi_language,
        "release_store": item.release_store,
        "release_group": item.release_group,
        "emulator": item.emulator,
        "has_dlc": item.has_dlc,
        "all_dlcs": item.all_dlcs,
        "dlc_count": item.dlc_count,
        "dlcs": item.dlcs,
        "has_bonus": item.has_bonus,
        "bonus_count": item.bonus_count,
        "bonuses": item.bonuses,
        "steam_appid": item.steam_appid,
        "external_ids": item.external_ids,
        "artwork": item.artwork,
        "screenshots": item.screenshots,
        "source_added_at": item.source_added_at,
        "play_via": item.play_via,
        "platforms": item.platforms,
        "release_date": item.release_date,
        "published_at": item.published_at,
        "updated_at": item.updated_at,
    }
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def _merge_incremental(slug: str, fresh: list[CatalogItem], old: list[CatalogItem] | None = None) -> list[CatalogItem]:
    """Merge an incremental scan without collapsing historical releases.

    A single game page can expose many versions and mirrors.  The old page_url keyed
    implementation kept only one row per page, which silently erased older LinuxRuleZ
    builds.  Match concrete payload identities first; use page+version/title only as a
    metadata fallback, and append genuinely new releases.
    """
    if old is None:
        old, _ = _read_old(slug)
    if not old:
        return fresh
    result = list(old)
    uri_owner: dict[str, dict[str, int]] = {}
    release_owner: dict[tuple[str, str], int] = {}
    for idx, item in enumerate(result):
        compatibility_keys = _release_compatibility_keys(item)
        for u in item.uris:
            ident = _cross_item_uri_identity(u)
            if ident:
                bucket = uri_owner.setdefault(ident, {})
                for key in compatibility_keys:
                    bucket.setdefault(key, idx)
        if item.page_url:
            discriminator=str(item.version or item.title or '').strip().casefold()
            if discriminator:
                release_owner.setdefault((item.page_url, discriminator), idx)
    for item in fresh:
        idx = None
        compatibility_keys = _release_compatibility_keys(item)
        for u in item.uris:
            ident = _cross_item_uri_identity(u)
            if not ident:
                continue
            bucket = uri_owner.get(ident, {})
            if str(getattr(u, "kind", "") or "").casefold() == "magnet":
                idx = next(iter(bucket.values()), None)
            else:
                idx = next((bucket[key] for key in compatibility_keys if key in bucket), None)
            if idx is not None:
                break
        if idx is None and item.page_url:
            discriminator=str(item.version or item.title or '').strip().casefold()
            if discriminator:
                idx=release_owner.get((item.page_url, discriminator))
        if idx is None:
            idx=len(result); result.append(item)
        else:
            # Preserve older mirrors for the same release during an incremental pass.
            previous=result[idx]
            seen={_download_uri_identity(u) for u in item.uris if u and u.url}
            item.uris.extend(u for u in previous.uris if u and u.url and _download_uri_identity(u) not in seen)
            result[idx]=_preserve_known_metadata(previous,item)
        current=result[idx]
        current_keys = _release_compatibility_keys(current)
        for u in current.uris:
            ident = _cross_item_uri_identity(u)
            if ident:
                bucket = uri_owner.setdefault(ident, {})
                for key in current_keys:
                    bucket.setdefault(key, idx)
        if current.page_url:
            discriminator=str(current.version or current.title or '').strip().casefold()
            if discriminator: release_owner[(current.page_url,discriminator)]=idx
    return result


def metadata_quality(items: list[CatalogItem]) -> dict[str, Any]:
    total = len(items)
    if not total:
        return {
            "total": 0, "version_pct": 0.0, "size_pct": 0.0, "date_pct": 0.0,
            "mode_pct": 0.0, "language_pct": 0.0, "genre_pct": 0.0,
            "password_pct": 0.0, "steam_appid_pct": 0.0, "page_url_pct": 0.0,
            "identity_pct": 0.0, "artwork_pct": 0.0, "screenshot_pct": 0.0,
            "package_uri_pct": 0.0, "package_type_counts": {},
            "direct_uri_pct": 0.0, "resolver_uri_pct": 0.0,
            "aria2_ready_uri_pct": 0.0, "aria2_promoted_uris": 0,
            "ready_uri_pct": 0.0, "runtime_uri_pct": 0.0,
            "legacy_resolver_uri_pct": 0.0, "download_readiness_counts": {},
            "items_with_direct_pct": 0.0, "items_with_resolver_pct": 0.0,
            "items_download_ready_pct": 0.0, "items_runtime_resolvable_pct": 0.0,
            "resolver_only_items": 0,
            "full_game_items": 0, "update_items": 0, "update_only_items": 0,
            "mixed_package_items": 0,
        }

    def pct(n: int) -> float:
        return round(n * 100.0 / total, 1)

    dates = sum(1 for x in items if x.published_at or x.updated_at or x.release_date)
    modes = sum(1 for x in items if x.multiplayer is not None or x.coop is not None)
    uri_total = sum(len(x.uris) for x in items)
    uri_classified = sum(1 for x in items for u in x.uris if getattr(u, "package_type", "unknown") != "unknown")
    package_uri_pct = round(uri_classified * 100.0 / uri_total, 1) if uri_total else 0.0
    resolver_uris = sum(1 for x in items for u in x.uris if str(getattr(u, "kind", "") or "").casefold() == "resolver")
    direct_uris = max(0, uri_total - resolver_uris)
    aria2_ready_uris = sum(1 for x in items for u in x.uris if getattr(u, "aria2c_ready", None) is True)
    aria2_promoted_uris = sum(1 for x in items for u in x.uris if getattr(u, "aria2c_ready", None) is True and getattr(u, "source_url", None))
    readiness_counts: dict[str, int] = {}
    for item in items:
        for uri in item.uris:
            state = classify_download_readiness(uri)
            readiness_counts[state] = readiness_counts.get(state, 0) + 1
    ready_uris = readiness_counts.get("ready", 0)
    runtime_uris = readiness_counts.get("runtime", 0)
    legacy_resolver_uris = readiness_counts.get("resolver", 0)
    items_with_direct = sum(1 for x in items if any(str(getattr(u, "kind", "") or "").casefold() != "resolver" for u in x.uris))
    items_with_resolver = sum(1 for x in items if any(str(getattr(u, "kind", "") or "").casefold() == "resolver" for u in x.uris))
    resolver_only_items = sum(1 for x in items if x.uris and all(str(getattr(u, "kind", "") or "").casefold() == "resolver" for u in x.uris))
    items_download_ready = sum(1 for x in items if any(classify_download_readiness(u) == "ready" for u in x.uris))
    items_runtime_resolvable = sum(1 for x in items if any(classify_download_readiness(u) in {"ready", "runtime"} for u in x.uris))
    package_type_counts: dict[str, int] = {}
    for item in items:
        for uri in item.uris:
            key = str(getattr(uri, "package_type", None) or "unknown")
            package_type_counts[key] = package_type_counts.get(key, 0) + 1
    return {
        "total": total,
        "version_pct": pct(sum(1 for x in items if x.version)),
        "size_pct": pct(sum(1 for x in items if x.size_bytes is not None or x.size_text)),
        "date_pct": pct(dates),
        "published_pct": pct(sum(1 for x in items if x.published_at)),
        "updated_pct": pct(sum(1 for x in items if x.updated_at)),
        "mode_pct": pct(modes),
        "language_pct": pct(sum(1 for x in items if x.language_count is not None)),
        "genre_pct": pct(sum(1 for x in items if x.genres)),
        "password_pct": pct(sum(1 for x in items if x.archive_password)),
        "steam_appid_pct": pct(sum(1 for x in items if x.steam_appid)),
        "page_url_pct": pct(sum(1 for x in items if x.page_url)),
        "identity_pct": pct(sum(1 for x in items if x.steam_appid or x.external_ids)),
        "artwork_pct": pct(sum(1 for x in items if x.artwork)),
        "screenshot_pct": pct(sum(1 for x in items if x.screenshots)),
        "package_uri_pct": package_uri_pct,
        "package_type_counts": package_type_counts,
        "direct_uri_pct": round(direct_uris * 100.0 / uri_total, 1) if uri_total else 0.0,
        "resolver_uri_pct": round(resolver_uris * 100.0 / uri_total, 1) if uri_total else 0.0,
        "aria2_ready_uri_pct": round(aria2_ready_uris * 100.0 / uri_total, 1) if uri_total else 0.0,
        "aria2_promoted_uris": aria2_promoted_uris,
        "ready_uri_pct": round(ready_uris * 100.0 / uri_total, 1) if uri_total else 0.0,
        "runtime_uri_pct": round(runtime_uris * 100.0 / uri_total, 1) if uri_total else 0.0,
        "legacy_resolver_uri_pct": round(legacy_resolver_uris * 100.0 / uri_total, 1) if uri_total else 0.0,
        "download_readiness_counts": readiness_counts,
        "items_with_direct_pct": pct(items_with_direct),
        "items_with_resolver_pct": pct(items_with_resolver),
        "items_download_ready_pct": pct(items_download_ready),
        "items_runtime_resolvable_pct": pct(items_runtime_resolvable),
        "resolver_only_items": resolver_only_items,
        "full_game_items": sum(1 for x in items if x.package_summary()["full_game_available"]),
        "update_items": sum(1 for x in items if x.package_summary()["update_available"]),
        "update_only_items": sum(1 for x in items if x.package_summary()["update_only"]),
        "mixed_package_items": sum(1 for x in items if x.package_summary()["mixed_packages"]),
    }


def _diff(old: list[CatalogItem], current: list[CatalogItem]) -> dict[str, int]:
    old_map = {_item_identity(x): x for x in old}
    new_map = {_item_identity(x): x for x in current}
    created = sum(1 for k in new_map if k not in old_map)
    removed = sum(1 for k in old_map if k not in new_map)
    updated = sum(1 for k in new_map if k in old_map and _signature(new_map[k]) != _signature(old_map[k]))
    return {"new_items": created, "updated_items": updated, "removed_items": removed}


def _guard_dedupe_integrity(slug: str, dedupe: dict[str, Any]) -> dict[str, Any]:
    """Stop one bad/common URI from collapsing an authoritative source.

    The historical export guard compares the new snapshot with the *previous* one.
    That cannot detect a snapshot that was already corrupted.  This guard evaluates
    the current raw scan before publication and catches both a catastrophic raw→final
    collapse and one giant cluster containing many different titles.
    """
    raw_count = int(dedupe.get("input_items") or 0)
    out_count = int(dedupe.get("output_items") or 0)
    distinct_titles = int(dedupe.get("largest_cluster_distinct_titles") or 0)
    cluster_items = int(dedupe.get("largest_cluster_items") or 0)
    collapse_pct = round(max(0, raw_count - out_count) * 100.0 / raw_count, 1) if raw_count else 0.0
    info = {
        "raw_items": raw_count, "materialized_items": out_count,
        "collapse_percent": collapse_pct,
        "largest_cluster_items": cluster_items,
        "largest_cluster_distinct_titles": distinct_titles,
        "largest_cluster_sample": list(dedupe.get("largest_cluster_sample") or [])[:12],
        "triggered": False,
    }
    reasons = []
    # Multi-feed aggregators (Hydra JSON) legitimately carry the same releases several
    # times (mirrors, overlapping feeds): their raw→deduplicated ratio is not a corruption
    # signal. The giant multi-title cluster check still applies to them.
    collapse_guard = True
    try:
        from app.plugins import PLUGINS
        collapse_guard = bool(getattr(PLUGINS.get(slug), "dedupe_collapse_guard", True))
    except Exception:
        pass
    if collapse_guard and raw_count >= 100 and collapse_pct > 65.0:
        reasons.append(f"effondrement raw→dédupliqué {raw_count}→{out_count} (-{collapse_pct}%)")
    if distinct_titles > 25:
        reasons.append(f"cluster géant {cluster_items} entrée(s) / {distinct_titles} titres distincts")
    if reasons:
        info["triggered"] = True
        info["reasons"] = reasons
        if not get_settings().get("export_guard_enabled", True):
            # The operator disabled export guards (Maintenance): report, don't block.
            info["enforced"] = False
            return info
        raise SuspiciousExportError(
            f"Garde-fou déduplication {slug}: " + " ; ".join(reasons) +
            ". Publication refusée; snapshot précédent conservé."
        )
    return info


def _guard_drop(slug: str, old_count: int, new_count: int) -> dict[str, Any]:
    settings = get_settings()
    info = {
        "enabled": settings["export_guard_enabled"],
        "old_count": old_count,
        "new_count": new_count,
        "max_drop_percent": settings["max_drop_percent"],
        "guard_min_items": settings["guard_min_items"],
        "triggered": False,
    }
    if not settings["export_guard_enabled"] or old_count < settings["guard_min_items"] or new_count >= old_count:
        return info
    drop_pct = round((old_count - new_count) * 100.0 / old_count, 1)
    info["drop_percent"] = drop_pct
    if drop_pct > settings["max_drop_percent"]:
        info["triggered"] = True
        raise SuspiciousExportError(
            f"Garde-fou export {slug}: {old_count} → {new_count} entrées (-{drop_pct}%). "
            f"Seuil autorisé: -{settings['max_drop_percent']}%. Ancien export conservé."
        )
    return info


def export_source(slug: str, source_name: str, items: list[CatalogItem], *, incremental: bool = False, scan_mode: str | None = None, baseline_complete: bool | None = None, scan_metrics: dict[str, Any] | None = None):
    old, _old_raw = _read_old(slug)
    old_scan = (_old_raw or {}).get("scan") or {}
    old_complete = old_scan.get("baseline_complete") is True
    old_provenance = (_old_raw or {}).get("_snapshot_provenance")
    fresh_scanned, dedupe_fresh = merge_duplicate_items(items)
    dedupe_integrity = _guard_dedupe_integrity(slug, dedupe_fresh)
    if incremental:
        items = _merge_incremental(slug, fresh_scanned, old=old)
    else:
        items = fresh_scanned
    items = [x for x in items if not is_known_test_fixture(x)]
    items, dedupe_final = merge_duplicate_items(items)
    identity_conflicts_removed = sanitize_steam_identity_conflicts(items)

    guard = _guard_drop(slug, len(old), len(items)) if old else {
        "enabled": get_settings()["export_guard_enabled"], "old_count": 0, "new_count": len(items), "triggered": False
    }
    diff = _diff(old, items)
    quality = metadata_quality(items)
    dedupe = {
        "raw_items": dedupe_fresh.get("input_items", len(items)),
        "materialized_items": dedupe_fresh.get("output_items", len(fresh_scanned)),
        "duplicate_items_merged": int(dedupe_fresh.get("duplicate_items_merged", 0)) + int(dedupe_final.get("duplicate_items_merged", 0)),
        "duplicate_uris_removed": int(dedupe_fresh.get("duplicate_uris_removed", 0)) + int(dedupe_final.get("duplicate_uris_removed", 0)),
        "largest_cluster_items": int(dedupe_fresh.get("largest_cluster_items", 0)),
        "largest_cluster_distinct_titles": int(dedupe_fresh.get("largest_cluster_distinct_titles", 0)),
        "largest_cluster_sample": list(dedupe_fresh.get("largest_cluster_sample") or [])[:12],
    }

    hydra = {"name": source_name, "downloads": [x.hydra_dict(False) for x in items]}
    hydra_enriched = {"name": f"{source_name} (enriched)", "downloads": [x.hydra_dict(True) for x in items]}
    scan_metrics = dict(scan_metrics or {})
    measured_fresh = scan_metrics.get("candidates_scanned")
    if measured_fresh is None:
        measured_fresh = len(fresh_scanned)
    stats = {
        "items": len(items),
        "uris": sum(len(x.uris) for x in items),
        "fresh_scanned": int(measured_fresh),
        "materialized_items": len(fresh_scanned),
        **diff,
        "dedupe": dedupe,
        "dedupe_integrity": dedupe_integrity,
        "quality": quality,
        "identity_conflicts_removed": identity_conflicts_removed,
    }
    if scan_metrics:
        stats["scan_metrics"] = scan_metrics
    # A delta merged onto a trusted complete snapshot remains a complete published
    # snapshot. Never let a stale runner hint downgrade that durable knowledge.
    if scan_mode == "full":
        baseline_complete = True
    elif incremental and old_complete:
        baseline_complete = True
    elif baseline_complete is None:
        baseline_complete = incremental and bool(old) and old_complete
    manifest = {
        "schema": "gamesourcehub-manifest-v1",
        "generatedAt": utc_now(),
        "source": slug,
        "sourceName": source_name,
        "scan": {
            "mode": scan_mode or ("incremental" if incremental else "full"),
            "fresh_scanned": int(measured_fresh),
            "materialized_items": len(fresh_scanned),
            "published_items": len(items),
            "baseline_complete": bool(baseline_complete),
            "baseline_provenance": old_provenance,
            "metrics": scan_metrics,
        },
        "stats": stats,
        "items": [x.manifest_dict() for x in items],
    }
    p1 = EXPORTS / "hydra" / f"{slug}.json"
    p2 = EXPORTS / "hydra-enriched" / f"{slug}.json"
    p3 = EXPORTS / "manifest" / f"{slug}.json"
    changed = {
        "hydra": _dump(p1, hydra),
        "hydra_enriched": _dump(p2, hydra_enriched),
        "manifest": _dump(p3, manifest),
    }
    _dump(STATE_MANIFESTS / f"{slug}.json", manifest)
    # Keep a separate last-known-complete snapshot that a later partial incremental
    # run is never allowed to overwrite.
    if bool(baseline_complete):
        _dump(COMPLETE_MANIFESTS / f"{slug}.json", manifest)
    return {
        **stats,
        "guard": guard,
        "changed": changed,
        "hydra": str(p1.relative_to(ROOT)),
        "hydra_enriched": str(p2.relative_to(ROOT)),
        "manifest": str(p3.relative_to(ROOT)),
    }


class _BuildGc:
    """0.1.454 (``GSH_BUILD_GC_FREEZE``, on by default): once the releases are loaded, they
    move to the collector's permanent generation and the collector runs less often. The
    identity passes allocate millions of small containers; each full collection walked the
    whole release graph (hundreds of thousands of objects) without ever finding garbage in it.
    Objects still go away as soon as nothing references them. ``release`` gives the frozen
    objects back to the collector before the caches are emptied for the exports."""

    def __init__(self):
        self._threshold = None
        self._frozen = False

    @staticmethod
    def enabled() -> bool:
        return str(os.getenv("GSH_BUILD_GC_FREEZE", "1") or "1").strip().casefold() not in {"0", "false", "no", "off"}

    def freeze(self) -> None:
        if not self.enabled() or self._frozen:
            return
        try:
            if gc.get_freeze_count():
                return  # someone else froze objects: their unfreeze is not ours to do
            self._threshold = gc.get_threshold()
            gc.freeze()
            self._frozen = True
            gc.set_threshold(50_000, 20, 20)
        except Exception:
            pass

    def release(self) -> None:
        if not self._frozen:
            return
        self._frozen = False
        try:
            gc.unfreeze()
        finally:
            if self._threshold is not None:
                gc.set_threshold(*self._threshold)
                self._threshold = None


def _build_unified_unlocked(*, force_identity_refresh: bool = False, identity_progress=None, identity_diagnostics=None, expected_generation: int | None = None):
    gc_state = _BuildGc()
    try:
        return _build_unified_steps(
            force_identity_refresh=force_identity_refresh, identity_progress=identity_progress,
            identity_diagnostics=identity_diagnostics, expected_generation=expected_generation, gc_state=gc_state,
        )
    finally:
        gc_state.release()


def _build_unified_steps(*, force_identity_refresh: bool, identity_progress, identity_diagnostics,
                         expected_generation: int | None, gc_state: _BuildGc):
    # v0.1.191: production diagnostics showed that source network scans often finish
    # in seconds while the unified/identity rebuild takes many minutes.  Record
    # bounded per-stage wall timings so the next diagnostic export identifies the
    # actual hot path before we make riskier architectural changes.
    _build_started = time.perf_counter()
    _timing_ms: dict[str, int] = {}
    _load_started = time.perf_counter()
    build_memory.begin("load_source_manifests")

    def _timed(name: str, func, *args, **kwargs):
        started = time.perf_counter()
        build_memory.begin(name)
        try:
            return func(*args, **kwargs)
        finally:
            build_memory.end()
            _timing_ms[name] = int((time.perf_counter() - started) * 1000)

    # Build from the safest source snapshot across exports/ and durable data/. This
    # lets a code deployment recreate exports/ without making unchanged sources
    # disappear from the unified catalog.
    slugs: set[str] = set()
    for directory in (EXPORTS / "manifest", STATE_MANIFESTS, COMPLETE_MANIFESTS):
        if not directory.exists():
            continue
        slugs.update(p.stem for p in directory.glob("*.json") if p.is_file())

    # v0.1.184: process one durable source manifest at a time.  The previous two-pass
    # implementation retained *all* parsed source-manifest dictionaries (including
    # their huge ``items`` arrays) while also retaining the materialized CatalogItem
    # graph.  On a 35k+ catalogue rich in mirrors this alone could consume multiple
    # GiB before identity/export even started.  `_read_old` already gives us the safe
    # materialized rows, so extract the tiny source stats immediately and release the
    # raw manifest before opening the next source.
    raw_items: list[CatalogItem] = []
    source_stats: dict[str, Any] = {}
    source_state: dict[str, Any] = {}
    # 0.1.454: the releases of the sources whose exports are up to date are built from their
    # manifests by worker processes (``GSH_PC_LOAD_WORKERS``), largest first; this process
    # keeps the choice of the snapshot, the export checks and the order of the sources.
    loader = _ParallelManifestLoader(sorted(slugs))
    try:
        for slug in sorted(slugs):
            chosen_items, raw, parallel = loader.take(slug)
            if parallel and not _rehydrate_source_exports(
                    str(slug), str(dict(raw).get("sourceName") or slug), {}, chosen_items, only_if_current=True):
                # The exports changed meanwhile: this source is read here, as before.
                chosen_items, raw = _read_old(slug)
                parallel = False
            if raw is None:
                continue
            clean = dict(raw)
            clean.pop("_snapshot_provenance", None)
            source_name = str(clean.get("sourceName") or slug)
            if not parallel:
                _rehydrate_source_exports(str(slug), source_name, clean, chosen_items)

            source_slug = clean.get("source")
            if source_slug:
                key = str(source_slug)
                scan = clean.get("scan") or {}
                stats = dict(clean.get("stats") or {})
                stats.update({
                    "scan_mode": scan.get("mode"),
                    "baseline_complete": scan.get("baseline_complete") is True,
                    "fresh_scanned": scan.get("fresh_scanned", stats.get("fresh_scanned")),
                    "published_items": scan.get("published_items", stats.get("items")),
                })
                if scan.get("baseline_provenance"):
                    stats["baseline_provenance"] = scan.get("baseline_provenance")
                source_stats[key] = stats
                source_state[key] = {
                    "mode": scan.get("mode"),
                    "baseline_complete": scan.get("baseline_complete") is True,
                    "fresh_scanned": scan.get("fresh_scanned"),
                    "published_items": scan.get("published_items"),
                    "generated_at": clean.get("generatedAt"),
                }
                source_state[key].update(source_runtime.public_state(key))

            raw_items.extend(x for x in chosen_items if not is_known_test_fixture(x))
            # Drop the raw JSON graph now.  Keeping it until the end of the identity pass
            # duplicates almost every title/URI/metadata string in memory.
            del clean, raw, chosen_items
    finally:
        loader.close()

    # Runtime availability is independent from durable catalog availability. A
    # source may fail its very first attempt and still needs to appear in sourceState.
    for key in source_runtime.list_slugs():
        row = source_state.setdefault(key, {})
        if isinstance(row, dict):
            row.update(source_runtime.public_state(key))
    _timing_ms["load_source_manifests"] = int((time.perf_counter() - _load_started) * 1000)
    build_memory.end()
    gc_state.freeze()

    # Canonicalize provider identity before dedupe so Hydra aliases such as
    # SteamRip/SteamRIP or onlinefix/Online-Fix.me cannot leak into consumers as
    # separate providers. Original labels remain in item.extra for provenance.
    for item in raw_items:
        source_id, source_name = canonical_source_identity(item.source)
        if source_name != item.source:
            item.extra = dict(item.extra or {})
            item.extra.setdefault("source_original", item.source)
            item.source = source_name
        item.extra = dict(item.extra or {})
        item.extra.setdefault("source_id", source_id)

    # Remove ambiguous store identities before consumers can use them for matching.
    # Downloads are preserved; only conflicting metadata is discarded.
    identity_conflicts_removed = sanitize_steam_identity_conflicts(raw_items)

    # v0.1.50: automatically enrich every unresolved canonical title before binding.
    # One cached bulk Steam index handles the whole catalogue; optional IGDB credentials
    # add a batched Steam->IGDB crosswalk without per-title fuzzy traffic.
    identity_scan = _timed("identity_provider_lookup", auto_enrich_identity_bindings, raw_items, force_refresh=force_identity_refresh, progress_cb=identity_progress, diagnostics=identity_diagnostics)
    # v0.1.139 / v54: one native GOG product must not leak from a base game to
    # Steam-identified DLCs/remakes. Clean that ownership before title binding can
    # reuse the stale external id.
    identity_gog_ownership_prebind = _timed("gog_ownership_prebind", reconcile_gog_product_ownership, raw_items, diagnostics=identity_diagnostics)
    identity_scan["gog_product_ownership_prebind_v54"] = identity_gog_ownership_prebind
    identity_bind = _timed("apply_identity_bindings", apply_identity_bindings, raw_items)
    # Final local fixed-point pass: a provider may have resolved one sibling late in
    # the scan, after the earlier propagation snapshot. Repair exact/equivalent raw
    # titles immediately instead of waiting for another full reindex.
    identity_reconcile = _timed("identity_sibling_reconcile", reconcile_identity_siblings, raw_items, diagnostics=identity_diagnostics)
    if identity_reconcile.get("propagated_groups"):
        identity_bind = _timed("apply_identity_bindings_after_siblings", apply_identity_bindings, raw_items)
    identity_scan["final_reconcile"] = identity_reconcile
    identity_scan["unresolved"] = max(0, int(identity_scan.get("unresolved") or 0) - int(identity_reconcile.get("resolved_groups", identity_reconcile.get("propagated_groups", 0)) or 0))

    # v0.1.137: a DLC/sibling AppID crosswalked by IGDB to the main game's entry must
    # not inherit the parent's metadata. Decided before enrichment, re-applied at the
    # publication boundary (later binding passes may copy the title binding back).
    # One cached IGDB metadata read for both pre-enrichment passes (the metadata cache
    # is one large JSON file; enrich_items_from_igdb reads it again just below).
    pre_enrich_ids = dlc_bundle_candidate_igdb_ids(raw_items) | shared_igdb_candidate_ids(raw_items)
    try:
        pre_enrich_meta = _timed("igdb_pre_enrich_metadata", _igdb_game_metadata, sorted(pre_enrich_ids), force_refresh=False)[0] if pre_enrich_ids else {}
    except Exception:
        pre_enrich_meta = {}

    def pre_enrich_lookup(ids):
        return {str(i): pre_enrich_meta[str(i)] for i in ids if str(i) in pre_enrich_meta}

    # v0.1.146 / v56: ``<Game>: <DLC> (v…) + N DLC`` is the complete game named after
    # its newest DLC; bind it to the base game, not to the DLC's AppID/IGDB entry.
    identity_scan["dlc_named_full_bundles_v56"] = _timed(
        "dlc_named_full_bundles", reconcile_dlc_named_full_bundles,
        raw_items, metadata_lookup=pre_enrich_lookup, diagnostics=identity_diagnostics,
    )
    identity_scan["shared_igdb_children"] = _timed(
        "shared_igdb_children", reconcile_shared_igdb_children,
        raw_items, metadata_lookup=pre_enrich_lookup, diagnostics=identity_diagnostics,
    )

    # Fetch metadata once before family consolidation so an already-bound sibling has
    # its authoritative IGDB release year available as a remake/reboot guard.  The
    # pass is ID-based and cached; there is no title guessing here.
    identity_metadata = _timed(
        "igdb_metadata_apply", enrich_items_from_igdb,
        raw_items, force_refresh=False, progress_cb=identity_progress, diagnostics=identity_diagnostics
    )

    # Exact official IGDB aliases are another safe local bridge.  This uses only
    # metadata already fetched by stable IGDB id; one alias must converge to exactly one
    # core identity and explicit release years must agree.
    identity_alias_reconcile = _timed("igdb_alias_reconcile", reconcile_igdb_alternative_names, raw_items, diagnostics=identity_diagnostics)
    identity_scan["igdb_alternative_name_reconcile"] = identity_alias_reconcile

    # v0.1.91: the historical binding key deliberately keeps raw normalized titles so
    # manual corrections never move.  That stability used to leave hundreds of
    # release-noise siblings as separate canonical games even when their cleaned
    # lookup/equivalence title was exactly identical.  Consolidate those families only
    # when core IDs and release-year evidence are conflict-free; unresolved siblings
    # share a title-only canonical ID while preserving every release row/URI.
    identity_lookup_families = _timed("exact_lookup_families", reconcile_exact_lookup_families, raw_items, diagnostics=identity_diagnostics)
    identity_scan["exact_lookup_family_reconcile"] = identity_lookup_families

    # Explicit ancillary/content packages (DLC/season pass/artbook/technical fixes)
    # can safely inherit a unique exact parent identity after normal provider work.
    # This keeps them as releases under the parent instead of fake standalone games.
    identity_parent_content = _timed("safe_parent_content", reconcile_safe_parent_content, raw_items, diagnostics=identity_diagnostics)
    identity_scan["safe_parent_content_reconcile"] = identity_parent_content

    # v0.1.135 / v52: a complete repack can contain DLC/OST/bonus files without being
    # an auxiliary package. Resolve those bundles to one exact local base identity
    # before mod/sidecar classification so the complete game remains installable.
    identity_full_bundle_parent = _timed("full_bundle_parent", reconcile_full_game_bundle_parent_content, raw_items, diagnostics=identity_diagnostics)
    identity_scan["full_game_bundle_parent_reconcile"] = identity_full_bundle_parent

    # v0.1.118: explicit mod/source-port packages can point to the real game without
    # pretending the mod itself is that game.  Unbound mod packages inherit a unique
    # exact base identity; already-bound mod entities keep their own IDs and expose the
    # base relation separately for GameDeck grouping/install semantics.
    identity_mod_parent = _timed("mod_parent_content", reconcile_mod_parent_content, raw_items, diagnostics=identity_diagnostics)
    identity_scan["mod_parent_content_reconcile"] = identity_mod_parent

    # v0.1.134: auxiliary/DLC media may have its own Steam/GOG identity while still
    # belonging to a base game. Preserve the child identity and expose the parent
    # relation instead of flattening it into a normal game or leaving it external.
    identity_auxiliary_parent = _timed("auxiliary_parent_content", reconcile_auxiliary_parent_content, raw_items, diagnostics=identity_diagnostics)
    identity_scan["auxiliary_parent_content_reconcile"] = identity_auxiliary_parent

    # v0.1.93: close the safe local graph in the same rebuild.  A newly-resolved family
    # can expose a clean canonical title which resolves another noisy sibling, and a
    # parent/alias attach can create trusted evidence for a later exact family.  Older
    # builds needed another full reindex for that chain to finish.
    identity_local_closure = _timed(
        "local_fixed_point_closure", reconcile_local_identity_closure,
        raw_items, diagnostics=identity_diagnostics, max_rounds=4
    )
    identity_scan["local_fixed_point_closure"] = identity_local_closure

    # v0.1.141 / v55: the local fixed point can resolve a clean base game *after* the
    # first mod-parent pass.  The 0.1.139 real export exposed this with Half-Life: Alyx
    # + NoVR Mod: the base identity existed by publication time, but the mod package
    # had already missed its only parent-reconcile opportunity.  Run the exact/fail-
    # closed relation pass once more at the fixed point; it is idempotent and performs
    # no network/fuzzy lookup.
    identity_mod_parent_postclosure = _timed(
        "mod_parent_postclosure", reconcile_mod_parent_content,
        raw_items, diagnostics=identity_diagnostics
    )
    identity_scan["mod_parent_content_reconcile_postclosure_v55"] = identity_mod_parent_postclosure

    # Parent/family closure can legitimately add new provider metadata; run the same
    # ownership guard once more at the fixed point so stale parent GOG ids cannot
    # survive publication.
    identity_gog_ownership_final = _timed("gog_ownership_final", reconcile_gog_product_ownership, raw_items, diagnostics=identity_diagnostics)
    identity_scan["gog_product_ownership_final_v54"] = identity_gog_ownership_final

    # A family/content row may have inherited a new IGDB id.  Older builds called
    # ``enrich_items_from_igdb(raw_items)`` again here, which re-walked every release
    # (36k+ in the 0.1.160 real export) even when only a handful of rows had gained a
    # new identity.  The first enrichment stamps the IGDB id used in
    # ``extra.metadata_sources.igdb``; after the local/family passes, a mismatch is an
    # exact and cheap dirty marker.  Restrict the second enrichment to those rows.
    # 0.1.424: the family passes are done. Their title-normalisation caches (pure functions,
    # about 340 MiB) are emptied before the last IGDB metadata read, the highest point of the
    # rebuild once the releases are loaded; the remaining passes recompute what they need.
    memo.clear_all()
    gc.collect()
    post_family_candidates = _post_family_igdb_candidates(raw_items)

    if post_family_candidates:
        post_family_metadata = _timed(
            "igdb_post_family_metadata", enrich_items_from_igdb,
            post_family_candidates, force_refresh=False, progress_cb=identity_progress, diagnostics=identity_diagnostics
        )
        post_family_metadata["candidate_items"] = len(post_family_candidates)
        identity_metadata["post_family"] = post_family_metadata
        for key in (
            "items_enriched", "covers_added", "covers_replaced_screenshot", "covers_replaced_banner", "descriptions_added",
            "screenshots_added", "artworks_added", "language_supports_added",
            "gameplay_added", "ratings_added", "links_added",
        ):
            identity_metadata[key] = int(identity_metadata.get(key) or 0) + int(post_family_metadata.get(key) or 0)

    # 0.1.360 (GameDeck GD-GSH-GENRES-20261121): one name per genre, tags apart.
    try:
        from app.services.genre_names import normalize_items as normalize_genre_names
        identity_scan["genre_names"] = _timed("genre_names", normalize_genre_names, raw_items)
    except Exception as exc:  # pragma: no cover - defensive, never blocks an export
        identity_scan["genre_names"] = {"error": type(exc).__name__}

    # 0.1.318: verified Steam store art for releases bound to an exact Steam app id that
    # still have no cover at all. Optional: a network error leaves the artwork unchanged.
    try:
        from app.services.steam_artwork import apply as apply_steam_artwork
        identity_scan["steam_artwork_fallback"] = _timed("steam_artwork_fallback", apply_steam_artwork, raw_items)
    except Exception as exc:  # pragma: no cover - defensive, never blocks an export
        identity_scan["steam_artwork_fallback"] = {"error": type(exc).__name__}

    # v0.1.94: explicit anthologies/tools/mod packs are not failed single-game
    # identities. Keep them in catalog/index with a typed role, but remove them from
    # the actionable "unmatched game" bucket instead of inventing a Steam/IGDB id.
    identity_residual_classification = _timed(
        "residual_classification", classify_unresolved_identity_content,
        raw_items, diagnostics=identity_diagnostics
    )
    identity_scan["residual_classification"] = identity_residual_classification

    # Report canonical unresolved groups, not the old raw binding-key count.  This is
    # the number the Library/identity UI actually represents after safe consolidation.
    canonical_groups: set[str] = set()
    canonical_unresolved_all: set[str] = set()
    canonical_unresolved: set[str] = set()
    residual_classes: dict[str, str] = {}
    for item in raw_items:
        identity = (item.extra or {}).get("identity") if isinstance(item.extra, dict) else {}
        gid = str((identity or {}).get("canonical_game_id") or normalized_title(item.title) or item.title)
        canonical_groups.add(gid)
        ids = dict(item.external_ids or {})
        if item.steam_appid:
            ids.setdefault("steam_appid", str(item.steam_appid))
        if not (str(ids.get("steam_appid") or "").strip() or str(ids.get("igdb_id") or "").strip()):
            canonical_unresolved_all.add(gid)
            identity_class = str((item.extra or {}).get("identity_class") or "") if isinstance(item.extra, dict) else ""
            if identity_class:
                residual_classes.setdefault(gid, identity_class)
            if identity_class not in {"composite", "auxiliary", "mod"} and not has_trusted_external_identity(ids):
                canonical_unresolved.add(gid)
    identity_scan["canonical_groups"] = len(canonical_groups)
    identity_scan["unresolved_all"] = len(canonical_unresolved_all)
    identity_scan["unresolved"] = len(canonical_unresolved)
    identity_scan["classified_non_game_or_composite"] = max(0, len(canonical_unresolved_all) - len(canonical_unresolved))

    # v0.1.112: persist a tiny canonical-group fingerprint so each reindex explains
    # structural drift instead of only exposing a changed total. This is diagnostic
    # state only; it never participates in matching/grouping. Lists are capped in the
    # public scan stats while the complete set stays local for the next comparison.
    group_snapshot = ROOT / "data" / "identity-cache" / "canonical-groups.json"
    previous_groups: set[str] = set()
    try:
        previous_payload = json.loads(group_snapshot.read_text(encoding="utf-8")) if group_snapshot.exists() else {}
        previous_groups = {str(x) for x in (previous_payload.get("groups") or []) if str(x)}
    except Exception:
        previous_groups = set()
    added_groups = sorted(canonical_groups - previous_groups) if previous_groups else []
    removed_groups = sorted(previous_groups - canonical_groups) if previous_groups else []
    identity_scan["canonical_group_delta"] = {
        "previous": len(previous_groups),
        "current": len(canonical_groups),
        "added": len(added_groups),
        "removed": len(removed_groups),
        "net": len(canonical_groups) - len(previous_groups) if previous_groups else 0,
        "baseline_created": not bool(previous_groups),
        "added_sample": added_groups[:100],
        "removed_sample": removed_groups[:100],
    }
    try:
        group_snapshot.parent.mkdir(parents=True, exist_ok=True)
        tmp_snapshot = group_snapshot.with_suffix('.json.tmp')
        tmp_snapshot.write_text(json.dumps({"normalizer_version": identity_scan.get("normalizer_version"), "groups": sorted(canonical_groups)}, ensure_ascii=False), encoding="utf-8")
        tmp_snapshot.replace(group_snapshot)
    except Exception:
        identity_scan["canonical_group_delta"]["snapshot_write_error"] = True

    # Unified dedupe is URI-based only. Same game title with a different magnet/direct
    # URL remains a distinct release; identical BTIH/direct URLs are merged, including
    # duplicates between native scrapers and imported Hydra feeds.
    merged_items, dedupe = _timed("merge_dedupe", merge_duplicate_items, raw_items, clone_items=False)
    # v0.1.184: raw_items ownership has moved into merged_items; clear the old list
    # immediately so the final export phase cannot retain duplicate references.
    raw_items.clear()
    gc.collect()
    # v0.1.100: run exact-family consolidation once more on the final release rows.
    # Some source/URI dedupe winners can differ from the row that carried the earlier
    # title-only canonical metadata. Re-running the same strict, non-fuzzy family pass
    # here guarantees catalog.index.json cannot resurrect already-collapsible siblings
    # such as repeated builds of one unresolved title.
    identity_scan["exact_lookup_family_reconcile_postmerge"] = _timed(
        "postmerge_exact_families", reconcile_exact_lookup_families,
        merged_items, diagnostics=identity_diagnostics
    )
    # v0.1.99: classify once more after release-level dedupe. Identity-class metadata
    # normally survives the merge, but the post-merge pass makes the canonical index
    # authoritative even when the winning duplicate came from a row without the tag.
    identity_scan["residual_classification_postmerge"] = _timed(
        "postmerge_residual_classification", classify_unresolved_identity_content,
        merged_items, diagnostics=identity_diagnostics
    )
    reapply_dlc_named_full_bundles(merged_items)
    reapply_shared_igdb_detachments(merged_items)
    # 0.1.401 (GameDeck GD-GSH-IDENTITY-20261129): identities are final here. A release
    # whose stated year designates another game keeps its identity and says it is to be
    # verified. Written last: in 0.1.400 the mark was set during the provider pass, the
    # reconcile steps then rebuilt the identity of most of these releases, and the
    # exported catalogue carried the mark for 8 releases out of 42 groups.
    try:
        identity_scan["stated_year_marks"] = _timed("stated_year_marks", settle_stated_year_marks, merged_items, identity_scan.get("stated_year_check"))
    except Exception as exc:  # pragma: no cover - defensive, never blocks an export
        identity_scan["stated_year_marks"] = {"error": type(exc).__name__}
    identity_scan["same_igdb_title_groups"] = _unify_same_igdb_titles(merged_items)
    identity_scan["editions_by_release_year"] = _assign_editions_by_release_year(merged_items)
    _annotate_display_titles(merged_items)
    _timing_ms["pre_export_total"] = int((time.perf_counter() - _build_started) * 1000)
    item_count = len(merged_items)
    low_memory_exports = _use_low_memory_exports(item_count)
    if not low_memory_exports:
        # 0.1.423: identities are final. The title-normalisation caches (pure functions) are
        # emptied before the exports; output does not change. 0.1.454: the streamed exports
        # empty them after catalog.json and the index's publication passes, which reuse them.
        gc_state.release()
        memo.clear_all()
        gc.collect()
    admin_overrides, admin_updated_at = _catalog_admin_overrides()
    admin_counts: dict[str, int] = {"catalog": 0, "index": 0, "media": 0}

    def _emit_export_progress(step: int, total: int, detail: str) -> None:
        # 0.1.423: one memory phase per export step (catalog, index + store, hydra…).
        names = ("catalog", "index_store", "hydra", "hydra_enriched", "media_registry")
        if step < total:
            build_memory.begin(f"export_{names[step] if step < len(names) else step}")
        else:
            build_memory.end()
        if identity_progress is None:
            return
        try:
            rss = _rss_mib()
            suffix = f" · RSS {rss:.0f} MiB" if rss is not None else ""
            identity_progress({
                "phase": "export_stream" if low_memory_exports else "export",
                "current": step, "total": total,
                "detail": detail + suffix,
            })
        except Exception:
            pass

    # Release the pre-merge list before creating any serialized representation.  The
    # merged list retains every surviving CatalogItem; keeping both lists only adds a
    # large reference graph during the most memory-intensive part of the rebuild.
    try:
        raw_items.clear()
    except Exception:
        pass
    gc.collect()

    _export_started = time.perf_counter()
    if low_memory_exports:
        generated_at = utc_now()
        base_catalog = {
            "schema": "gamesourcehub-manifest-v1",
            "generatedAt": generated_at,
            "sourceStats": source_stats,
            "sourceState": source_state,
            "identityConflictsRemoved": identity_conflicts_removed,
            "identityScan": identity_scan,
            "identityBinding": identity_bind,
            "identityMetadata": identity_metadata,
            "dedupe": dedupe,
        }
        catalog_meta = dict(base_catalog)
        apply_runtime_resolver_advertisement(catalog_meta)
        apply_media_service_advertisement(catalog_meta)
        apply_catalog_discovery(catalog_meta, role="catalog")
        base_keys = list(base_catalog)
        tail_catalog = [(k, catalog_meta[k]) for k in catalog_meta if k not in base_catalog]

        # The identity phase can legitimately take many minutes for a large catalogue.
        # Hold the generation lock only for final local writes, exactly as the legacy
        # path does, but serialize each large representation sequentially.
        # 0.1.454: the download plan of each release is built once for catalog.json and
        # reused by the index (``download_options_cache``); the media registry takes the rows
        # of the index pass (``MediaStager``) instead of a fifth manifest per release.
        with _unified_generation_lock, download_options_cache(), _MediaSlot() as media:
            found = _stale_generation(expected_generation)
            if found is not False:
                raise StaleUnifiedBuildError(
                    f"unified build obsolète (generation {expected_generation} -> {found})"
                )
            _emit_export_progress(0, 5, f"Export catalogue bas-mémoire ({item_count} releases)")
            catalog_path = EXPORTS / "unified" / "catalog.json"
            # 0.1.445: the public catalogue and the durable copy come from one pass over
            # the releases (one manifest_dict and one JSON encoding per release instead of
            # two). Keep the recovery projection complete: client files may omit a
            # quarantined URL, but a successful recheck must be able to restore it.
            # Same trailing keys, values and order as catalog_admin's post-pass.
            public_tail = tail_catalog + [
                ("catalogAdminOverridesApplied", _Deferred(lambda: admin_counts["catalog"] or _OMIT)),
                ("catalogAdminOverridesUpdatedAt", _Deferred(lambda: admin_updated_at if admin_counts["catalog"] else _OMIT))]
            if _one_pass_export_fits(catalog_path, DURABLE_UNIFIED):
                c, _durable_changed = _write_catalog_and_durable(
                    catalog_path, DURABLE_UNIFIED,
                    [(k, base_catalog[k]) for k in base_keys],
                    (public_catalog_item(row) for row in _with_admin_overrides(
                        (x.manifest_dict() for x in merged_items), admin_overrides, admin_counts, "catalog")),
                    public_tail=public_tail,
                    durable_tail=tail_catalog,
                )
            else:
                # Not enough room for both temporary files: the 0.1.444 two-pass export
                # (public file written and committed before the durable one starts).
                _log_export_disk_fallback(catalog_path)
                c = _atomic_stream_json_object(
                    catalog_path,
                    [(k, base_catalog[k]) for k in base_keys]
                    + [("items", _stream_array(public_catalog_item(row) for row in _with_admin_overrides(
                        (x.manifest_dict() for x in merged_items), admin_overrides, admin_counts, "catalog")))]
                    + public_tail,
                )
                _atomic_stream_json_object(DURABLE_UNIFIED,
                    [(k, base_catalog[k]) for k in base_keys]
                    + [("items", _stream_array((public_catalog_item(row) for row in _with_admin_overrides(
                        (x.manifest_dict() for x in merged_items), admin_overrides, {"catalog": 0}, "catalog")), quality=False))]
                    + tail_catalog)

            gc.collect()

            _emit_export_progress(1, 5, "Index compact")
            # Publication passes first (they change releases): every index row and game,
            # the hydra lists and the media registry are built after them, as before.
            index_games_acc = _IndexGameGroups(_index_prepare(merged_items))
            # 0.1.423: identities are final. The title-normalisation caches (pure functions)
            # are emptied before the remaining exports; output does not change. 0.1.454: after
            # catalog.json and the publication passes above, which reuse them.
            gc_state.release()
            memo.clear_all()
            gc.collect()
            media_error: list[str] = []
            try:
                media.stager = MediaStager().start()
            except Exception as exc:
                media.stager = None
                media_error.append(type(exc).__name__)
            index_games_holder: list[list[dict[str, Any]]] = []

            def index_rows():
                for item in merged_items:
                    d = item.manifest_dict()
                    index_games_acc.add(item, d)
                    row = _catalog_index_row(d)
                    art = row.get("artwork")
                    if type(art) is dict:
                        # The index override changes the row's artwork in place; the
                        # manifest still goes to the media registry below.
                        row["artwork"] = dict(art)
                    yield row
                    # The row is written. The media override is applied to the manifest last.
                    if media.stager is not None:
                        try:
                            for media_row in _with_admin_overrides((d,), admin_overrides, admin_counts, "media"):
                                media.stager.add(media_row)
                        except Exception as exc:
                            media.discard()
                            media_error.append(type(exc).__name__)
                    del d, row

            def index_game_rows():
                index_games_holder.append(index_games_acc.finalize())
                yield from index_games_holder[0]
            index_base = {
                "schema": "gamesourcehub-index-v1",
                "generatedAt": generated_at,
                "sourceStats": source_stats,
                "identityScan": identity_scan,
                "identityBinding": identity_bind,
                "identityMetadata": identity_metadata,
                "dedupe": dedupe,
            }
            index_meta = dict(index_base)
            apply_runtime_resolver_advertisement(index_meta)
            apply_media_service_advertisement(index_meta)
            apply_catalog_discovery(index_meta, role="index")
            tail_index = [(k, index_meta[k]) for k in index_meta if k not in index_base]
            index_path = EXPORTS / "unified" / "catalog.index.json"

            def snapshot_before_index(tmp: Path) -> None:
                # 0.1.445: build the store snapshot from the new index before it replaces
                # the old one. The rename keeps the file's size and mtime, so the snapshot
                # is current the moment the index is. Before, the index was replaced first
                # and download details and release lists answered 503 for the whole
                # snapshot rebuild (minutes in production).
                try:
                    with build_memory.phase("storefront_snapshot"):
                        storefront.rebuild(index_games_holder[0], index_path=index_path,
                                           fingerprint=storefront._source_fingerprint(tmp))
                except Exception as exc:
                    print(f"[GameSourceHub] Discovery snapshot: {type(exc).__name__}: {exc}", flush=True)

            i = _atomic_stream_json_object(
                index_path,
                [(k, index_base[k]) for k in index_base]
                + [("items", _stream_array(_with_admin_overrides(index_rows(), admin_overrides, admin_counts, "index")))]
                + [("games", _stream_array(_with_admin_overrides(index_game_rows(), admin_overrides, admin_counts, "index")))]
                + tail_index,
                before_replace=snapshot_before_index,
            )
            # Storefront is a non-critical derived snapshot: publish it only after the
            # compact index is durable; failure must never block game/source exports.
            # An unchanged index (or a snapshot made stale by something else) still
            # rebuilds here, as before.
            try:
                if not storefront.current(index_path):
                    with build_memory.phase("storefront_snapshot"):
                        storefront.rebuild(index_games_holder[0], index_path=index_path)
            except Exception as exc:
                print(f"[GameSourceHub] Discovery snapshot: {type(exc).__name__}: {exc}", flush=True)
            del index_games_holder, index_games_acc, index_meta, index_base, tail_index
            gc.collect()

            _emit_export_progress(2, 5, "Hydra compact")
            h = _write_unified_hydra("hydra.json",
                [("name", "GameSourceHub - All Sources"),
                 ("downloads", _stream_array((x.hydra_dict(False) for x in merged_items), quality=False))])
            gc.collect()

            _emit_export_progress(3, 5, "Hydra enrichi")
            e = _write_unified_hydra("hydra-enriched.json",
                [("name", "GameSourceHub - All Sources (enriched)"),
                 ("downloads", _stream_array((x.hydra_dict(True) for x in merged_items), quality=False))])
            gc.collect()

            _emit_export_progress(4, 5, "Registre média")
            try:
                stager, media.stager = media.stager, None
                if stager is None:
                    raise _MediaStagingError(media_error[0] if media_error else "RuntimeError")
                media_registry = stager.finish(prune=True)
            except _MediaStagingError as exc:
                media_registry = {"error": str(exc)}
            except Exception as exc:
                media_registry = {"error": type(exc).__name__}
            _emit_export_progress(5, 5, "Exports terminés")

        _build_timing_ms = {**_timing_ms,
            "export": int((time.perf_counter() - _export_started) * 1000),
            "total": int((time.perf_counter() - _build_started) * 1000),
        }
        return {
            "items": item_count,
            "downloads": item_count,
            "dedupe": dedupe,
            "identity_conflicts_removed": identity_conflicts_removed,
            "identity_scan": identity_scan,
            "identity_binding": identity_bind,
            "identity_metadata": identity_metadata,
            "media_registry": media_registry,
            "low_memory_exports": True,
            "export_rss_mib": _rss_mib(),
            "build_timing_ms": _build_timing_ms,
            "catalog_admin_applied": {**admin_counts, "games": len(admin_overrides)},
            "changed": {"catalog": c, "catalog_index": i, "hydra": h, "hydra_enriched": e},
        }

    # Small catalogues keep the historical in-memory path.  It preserves byte-stable
    # no-op detection in tests/development while large production libraries use the
    # bounded-memory writer above.
    catalog_items = list(_with_admin_overrides(
        (public_catalog_item(x.manifest_dict()) for x in merged_items), admin_overrides, admin_counts, "catalog"))
    admin_counts["media"] = admin_counts["catalog"]
    hydra_downloads = [x.hydra_dict(False) for x in merged_items]
    hydra_enriched = [x.hydra_dict(True) for x in merged_items]

    unified_catalog = {
        "schema": "gamesourcehub-manifest-v1",
        "generatedAt": utc_now(),
        "sourceStats": source_stats,
        "sourceState": source_state,
        "identityConflictsRemoved": identity_conflicts_removed,
        "identityScan": identity_scan,
        "identityBinding": identity_bind,
        "identityMetadata": identity_metadata,
        "dedupe": dedupe,
        "items": catalog_items,
    }
    with _unified_generation_lock:
        found = _stale_generation(expected_generation)
        if found is not False:
            raise StaleUnifiedBuildError(
                f"unified build obsolète (generation {expected_generation} -> {found})"
            )
        apply_runtime_resolver_advertisement(unified_catalog)
        apply_media_service_advertisement(unified_catalog)
        apply_catalog_discovery(unified_catalog, role="catalog")
        if admin_counts["catalog"]:
            unified_catalog["catalogAdminOverridesApplied"] = admin_counts["catalog"]
            unified_catalog["catalogAdminOverridesUpdatedAt"] = admin_updated_at
        c = _dump(EXPORTS / "unified" / "catalog.json", public_catalog_document(unified_catalog))
        _dump(DURABLE_UNIFIED, unified_catalog)
        index_catalog = {
            "schema": "gamesourcehub-index-v1",
            "generatedAt": unified_catalog["generatedAt"],
            "sourceStats": source_stats,
            "identityScan": identity_scan,
            "identityBinding": identity_bind,
            "identityMetadata": identity_metadata,
            "dedupe": dedupe,
            "items": list(_with_admin_overrides(
                (_catalog_index_item(x) for x in merged_items), admin_overrides, admin_counts, "index")),
            "games": list(_with_admin_overrides(
                iter(_catalog_index_games(merged_items)), admin_overrides, admin_counts, "index")),
        }
        apply_runtime_resolver_advertisement(index_catalog)
        apply_media_service_advertisement(index_catalog)
        apply_catalog_discovery(index_catalog, role="index")
        i = _dump(EXPORTS / "unified" / "catalog.index.json", index_catalog)
        try:
            if not storefront.current(EXPORTS / "unified" / "catalog.index.json"):
                storefront.rebuild(index_catalog["games"], index_path=EXPORTS / "unified" / "catalog.index.json")
        except Exception as exc:
            print(f"[GameSourceHub] Discovery snapshot: {type(exc).__name__}: {exc}", flush=True)
        _dump(_unified_twin("hydra.json"), {"name": "GameSourceHub - All Sources", "downloads": hydra_downloads})
        h = _refilter_unified_hydra("hydra.json")
        _dump(_unified_twin("hydra-enriched.json"), {"name": "GameSourceHub - All Sources (enriched)", "downloads": hydra_enriched})
        e = _refilter_unified_hydra("hydra-enriched.json")
        try:
            media_registry = register_media_catalog_items(catalog_items, prune=True)
        except Exception as exc:
            media_registry = {"error": type(exc).__name__}
    _build_timing_ms = {**_timing_ms,
        "export": int((time.perf_counter() - _export_started) * 1000),
        "total": int((time.perf_counter() - _build_started) * 1000),
    }
    return {
        "items": len(catalog_items),
        "downloads": len(hydra_downloads),
        "dedupe": dedupe,
        "identity_conflicts_removed": identity_conflicts_removed,
        "identity_scan": identity_scan,
        "identity_binding": identity_bind,
        "identity_metadata": identity_metadata,
        "media_registry": media_registry,
        "low_memory_exports": False,
        "build_timing_ms": _build_timing_ms,
        "catalog_admin_applied": {**admin_counts, "games": len(admin_overrides)},
        "changed": {"catalog": c, "catalog_index": i, "hydra": h, "hydra_enriched": e},
    }


class _MediaSlot:
    """The media rows staged by an export; dropped when the export leaves without applying them."""

    def __init__(self):
        self.stager: MediaStager | None = None

    def discard(self) -> None:
        stager, self.stager = self.stager, None
        if stager is not None:
            stager.discard()

    def __enter__(self) -> "_MediaSlot":
        return self

    def __exit__(self, *exc) -> bool:
        self.discard()
        return False


class _MediaStagingError(Exception):
    """The media rows of the index pass could not be staged (the error's class name)."""


def _igdb_display_name(extra: dict[str, Any], igdb_id: Any) -> str | None:
    """IGDB name stored by ``enrich_items_from_igdb`` — only for the *current* IGDB id."""
    name = str(extra.get("igdb_name") or "").strip()
    if not name or not str(igdb_id or "").strip():
        return None
    sources = extra.get("metadata_sources") if isinstance(extra.get("metadata_sources"), dict) else {}
    return name if str(sources.get("igdb") or "") == str(igdb_id) else None


def _igdb_launch_date(extra: dict[str, Any], igdb_id: Any) -> str | None:
    """Launch date stored by ``enrich_items_from_igdb`` — only for the *current* IGDB id (0.1.417)."""
    from app.services.launch_dates import valid
    date = valid(extra.get("igdb_release_date"))
    if not date or not str(igdb_id or "").strip():
        return None
    sources = extra.get("metadata_sources") if isinstance(extra.get("metadata_sources"), dict) else {}
    return date if str(sources.get("igdb") or "") == str(igdb_id) else None


def _group_display_title(
    canonical: Any, member_titles: list[str], *, igdb_name: str | None, identity_class: Any,
    bundle_prefix_ok: bool = False,
) -> str:
    """Display name of a canonical game (see ``display_title_for``).

    The canonical title is the first release of the group; after v56 rebinds that can
    be ``Total War: WARHAMMER III - Lords of the End Times`` while the group also holds
    the plain base-game release. The IGDB name is accepted when it is
    provider-equivalent to *any* member title, and, for groups holding a DLC-named
    full-game bundle (rebound to its base game by v56), when it is a word prefix of
    that member's cleaned title.
    """
    display = display_title_for(canonical, igdb_name=igdb_name, identity_class=identity_class)
    name = str(igdb_name or "").strip()
    if not name or display == name:
        return display
    if str(identity_class or "").strip().lower() in {"composite", "mod", "auxiliary"}:
        return display
    for title in member_titles:
        if title != canonical and display_title_for(title, igdb_name=name, identity_class=identity_class) == name:
            return name
    if bundle_prefix_ok:
        name_tokens = _provider_equivalent_title_key(name).split()
        for title in [str(canonical or "")] + list(member_titles):
            tokens = _provider_equivalent_title_key(lookup_title(title)).split()
            if name_tokens and len(tokens) > len(name_tokens) and tokens[:len(name_tokens)] == name_tokens:
                return name
    return display


def _unify_same_igdb_titles(items: list[CatalogItem]) -> dict[str, int]:
    """0.1.420: one canonical game when two Steam apps carry the same IGDB game and title.

    Reported by the owner on 1 December 2026: « Grand Theft Auto: San Andreas » showed twice
    on PC, under Steam apps 12120 and 12250 (both « Grand Theft Auto: San Andreas » on Steam,
    both IGDB 732). The canonical ID is built from the Steam app first, so each app made its
    own card. Two canonical games join when some release of each carries the same IGDB game
    *and* the title of one contains the other's, word for word (parentheses removed):
    « Project CARS » and « Project CARS Game of the Year Edition », « Wheelman » and « Vin
    Diesel Wheelman ». A wrong IGDB link alone never joins two games: « TRAIL OUT: Moto Rush »
    and « TRAIL OUT: Zhenkas Legacy » stay apart. The game with the most releases keeps its ID
    (then the lowest Steam app); release IDs do not change, the former ID is an alias.

    0.1.421: the first version compared whole titles of the releases that carry the IGDB ID
    only, and joined nothing in production (« GTA/Grand Theft Auto: San Andreas »).
    """
    stats = {"groups_joined": 0, "items_moved": 0}
    by_gid: dict[str, list[CatalogItem]] = {}
    every: dict[str, list[CatalogItem]] = {}
    igdb_of: dict[str, set[str]] = {}
    for item in items:
        extra = item.extra if isinstance(item.extra, dict) else None
        ident = extra.get("identity") if extra else None
        if not isinstance(ident, dict):
            continue
        gid = str(ident.get("canonical_game_id") or "")
        if not gid.startswith(("pc:steam:", "pc:igdb:")):
            continue
        # Mods and add-ons filed under a game move with it, but do not decide a join.
        every.setdefault(gid, []).append(item)
        if extra.get("identity_class") in ("mod", "auxiliary", "composite"):
            continue
        by_gid.setdefault(gid, []).append(item)
        igdb = str(strong_ids(item).get("igdb_id") or "").strip()
        if igdb:
            igdb_of.setdefault(gid, set()).add(igdb)
        if gid.startswith("pc:igdb:"):
            igdb_of.setdefault(gid, set()).add(gid.rsplit(":", 1)[1])

    def words(raw: Any) -> tuple[str, ...]:
        text = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(raw or ""))
        return tuple(w for w in re.split(r"[\W_]+", normalized_title(text) or "") if w)

    def title_keys(rows: list[CatalogItem]) -> set[tuple[str, ...]]:
        keys = set()
        for row in rows:
            ident = (row.extra or {}).get("identity") or {}
            for raw in (ident.get("canonical_title"), ident.get("display_title"), row.title):
                key = words(raw)
                if key:
                    keys.add(key)
        return keys

    def contains(big: tuple[str, ...], small: tuple[str, ...]) -> bool:
        if len(small) > len(big) or (len(small) < 2 and len("".join(small)) < 6):
            return False
        return any(big[i:i + len(small)] == small for i in range(len(big) - len(small) + 1))

    def related(a: set[tuple[str, ...]], b: set[tuple[str, ...]]) -> bool:
        return any(contains(x, y) or contains(y, x) for x in a for y in b)

    def steam_rank(gid: str) -> int:
        tail = gid.rsplit(":", 1)[-1]
        return int(tail) if gid.startswith("pc:steam:") and tail.isdigit() else 10**12

    by_igdb: dict[str, list[str]] = {}
    for gid, ids in igdb_of.items():
        for igdb in ids:
            by_igdb.setdefault(igdb, []).append(gid)
    parent: dict[str, str] = {}

    def root(x: str) -> str:
        while parent.get(x, x) != x:
            x = parent[x]
        return x
    keys_cache: dict[str, set[tuple[str, ...]]] = {}
    for gids in by_igdb.values():
        if len(gids) < 2:
            continue
        gids = sorted(set(gids))
        for gid in gids:
            if gid not in keys_cache:
                keys_cache[gid] = title_keys(by_gid.get(gid, []))
        for i, a in enumerate(gids):
            for b in gids[i + 1:]:
                if root(a) != root(b) and related(keys_cache[a], keys_cache[b]):
                    parent[root(b)] = root(a)
    clusters: dict[str, list[str]] = {}
    for gid in by_gid:
        clusters.setdefault(root(gid), []).append(gid)
    for members in clusters.values():
        if len(members) < 2:
            continue
        keep = sorted(members, key=lambda g: (-len(by_gid.get(g, [])), steam_rank(g), g))[0]
        stats["groups_joined"] += 1
        for gid in members:
            if gid == keep:
                continue
            for row in every.get(gid, []):
                ident = row.extra["identity"]
                ident["merged_from_canonical_game_id"] = gid
                ident["canonical_game_id"] = keep
                stats["items_moved"] += 1
    return stats


def _explicit_year(text: str) -> int | None:
    """A year written in brackets in a source title: « … (2005) », « [2005] » (0.1.423)."""
    found = re.search(r"[\(\[]\s*((?:19|20)\d{2})\s*[\)\],]", text)
    return int(found.group(1)) if found else None


def _assign_editions_by_release_year(items: list[CatalogItem]) -> dict[str, int]:
    """0.1.423: a title shared by a game and its remaster goes to the one released that year.

    Asked by the owner on 1 December 2026: « je veux juste la date de sortie officielle / réelle
    du jeu ou la réédition ». Sources write « Grand Theft Auto: San Andreas » for the 2005 PC game
    (Steam 12120) and for the 2021 Definitive Edition (Steam 1547000), so the identity pass marks
    a release that carries no ID of its own as ambiguous and leaves it alone under its title
    (19 releases, 8 titles in production). Such a release joins a game only when the release
    year its source states (``source_release_year``, the page, or a year in its title; never
    the date a site put it online) is within one year of that game's official first release
    (IGDB), and of no other game sharing the title. Every game sharing the title must have an
    official date; otherwise nothing changes. Release IDs, confidence and source IDs do not
    change; the evidence is kept in ``identity.edition_by_release_year``. The former game ID
    becomes an alias only when none of its releases stays behind.
    """
    from app.services import source_release_years

    stats: dict[str, Any] = {"candidates": 0, "assigned": 0, "undated_games": 0, "no_single_match": 0, "no_stated_year": 0, "samples": []}

    def note(reason: str, item: CatalogItem, stated: Any, games: set[str]) -> None:
        stats[reason] += 1
        if len(stats["samples"]) < 25:
            stats["samples"].append({"reason": reason, "title": str(item.title)[:120], "source": item.source,
                                     "statedYear": stated, "games": {g: game_year.get(g) for g in sorted(games)}})
    game_year: dict[str, int] = {}
    by_title: dict[str, set[str]] = {}
    pending: list[tuple[CatalogItem, str]] = []
    rows_of: dict[str, int] = {}
    for item in items:
        extra = item.extra if isinstance(item.extra, dict) else None
        ident = extra.get("identity") if extra else None
        if not isinstance(ident, dict):
            continue
        gid = str(ident.get("canonical_game_id") or "")
        rows_of[gid] = rows_of.get(gid, 0) + 1
        ids = strong_ids(item)
        if gid.startswith(("pc:steam:", "pc:igdb:")) and not ident.get("ambiguous"):
            igdb = str(ids.get("igdb_id") or "")
            date = _igdb_launch_date(extra, igdb)
            if date:
                game_year[gid] = min(game_year.get(gid, 9999), int(date[:4]))
            key = normalized_title(item.title)
            if key:
                by_title.setdefault(key, set()).add(gid)
        elif gid.startswith("pc:title:") and ident.get("ambiguous") and not (ids.get("steam_appid") or ids.get("igdb_id")):
            pending.append((item, gid))
    if not pending:
        return stats
    pages = source_release_years._read_cache()
    moved_from: dict[str, int] = {}
    decisions: list[tuple[CatalogItem, str, str, dict[str, Any]]] = []
    for item, gid in pending:
        games = by_title.get(normalized_title(item.title)) or set()
        if not games:
            continue
        stats["candidates"] += 1
        stated = (source_release_years.stated_year(item, pages) or _identity_explicit_title_year(item)
                  or _explicit_year(str((item.extra or {}).get("source_title") or "")))
        if not stated:
            note("no_stated_year", item, None, games)
            continue
        if any(g not in game_year for g in games):
            note("undated_games", item, stated, games)
            continue
        matching = [g for g in games if abs(game_year[g] - int(stated)) <= 1]
        if len(matching) != 1:
            note("no_single_match", item, stated, games)
            continue
        evidence = {"statedYear": int(stated), "officialYear": game_year[matching[0]],
                    "games": {g: game_year[g] for g in sorted(games)}, "contractVersion": 1}
        decisions.append((item, gid, matching[0], evidence))
        moved_from[gid] = moved_from.get(gid, 0) + 1
    for item, gid, target, evidence in decisions:
        ident = item.extra["identity"]
        ident["edition_by_release_year"] = {**evidence, "fromCanonicalGameId": gid}
        if moved_from.get(gid) == rows_of.get(gid):
            ident["merged_from_canonical_game_id"] = gid
        ident["canonical_game_id"] = target
        ident["ambiguous"] = False
        method = str(ident.get("match_method") or "title_only")
        if "stated_release_year_edition" not in method:
            ident["match_method"] = method + "+stated_release_year_edition"
        stats["assigned"] += 1
    return stats


def _annotate_display_titles(items: list[CatalogItem]) -> None:
    """Add ``display_title`` to each item's identity (promoted to the catalog root)."""
    for item in items:
        extra = item.extra if isinstance(item.extra, dict) else None
        identity = extra.get("identity") if extra else None
        if not isinstance(identity, dict):
            continue
        identity["display_title"] = display_title_for(
            identity.get("canonical_title") or item.title,
            igdb_name=_igdb_display_name(extra, strong_ids(item).get("igdb_id")),
            identity_class=extra.get("identity_class"),
        )


def _identity_payload(d: dict[str, Any]) -> dict[str, Any]:
    extra = d.get("extra") or {}
    identity = dict(extra.get("identity") or {})
    ids = dict(d.get("external_ids") or {})
    if d.get("steam_appid"):
        ids.setdefault("steam_appid", str(d["steam_appid"]))
    canonical = d.get("canonical_title") or identity.get("canonical_title") or d.get("title")
    igdb_id = str(d.get("igdb_id") or ids.get("igdb_id") or "").strip() or None
    identity_class = d.get("identity_class") or extra.get("identity_class")
    return {
        "canonical_game_id": d.get("canonical_game_id") or identity.get("canonical_game_id"),
        "canonical_title": canonical,
        "display_title": display_title_for(
            canonical, igdb_name=_igdb_display_name(extra, igdb_id), identity_class=identity_class,
        ),
        "igdb_name": _igdb_display_name(extra, igdb_id),
        "igdb_launch_date": _igdb_launch_date(extra, igdb_id),
        "merged_from_canonical_game_id": identity.get("merged_from_canonical_game_id"),
        "release_id": d.get("release_id") or identity.get("release_id"),
        "match_method": d.get("match_method") or identity.get("match_method"),
        "confidence": d.get("confidence") if d.get("confidence") is not None else identity.get("confidence"),
        "binding_version": d.get("binding_version") if d.get("binding_version") is not None else identity.get("binding_version"),
        "ambiguous": bool(d.get("identity_ambiguous") or identity.get("ambiguous")),
        "igdb_id": igdb_id,
        "external_ids": ids,
        "identity_class": identity_class,
        "identity_class_reason": d.get("identity_class_reason") or extra.get("identity_class_reason"),
        "content_role": d.get("content_role") or extra.get("content_role"),
        "base_game_identity": d.get("base_game_identity") or extra.get("base_game_identity"),
        "mod_identity": d.get("mod_identity") or extra.get("mod_identity"),
        "auxiliary_identity": d.get("auxiliary_identity") or extra.get("auxiliary_identity"),
        "composite_components": d.get("composite_components") or extra.get("composite_components"),
        "includes_base_game": d.get("includes_base_game") if d.get("includes_base_game") is not None else extra.get("includes_base_game"),
        "requires_base_game": d.get("requires_base_game") if d.get("requires_base_game") is not None else extra.get("requires_base_game"),
    }


def _version_sort_key(value: Any) -> tuple:
    import re
    text = str(value or "").strip()
    if not text:
        return (0, ())
    nums = tuple(int(x) for x in re.findall(r"\d+", text)[:8])
    return (1 if nums else 0, nums, text.casefold())


def _index_description(value: Any, *, max_chars: int = 1600) -> str | None:
    """Preserve bounded game prose for Discovery without bloating the compact index.

    Descriptions belong to canonical games, not release lists.  Keep a plain,
    short excerpt; the full description still lives in catalog.json.
    """
    if not isinstance(value, str):
        return None
    clean = re.sub(r"\s+", " ", value).strip()
    return clean[:max_chars].rstrip() or None


def _index_prepare(items: list[CatalogItem]) -> dict[int, str]:
    """Publication passes run on the releases just before the compact index (0.1.454: split
    out of ``_catalog_index_games`` so the index export runs them once, before its first row);
    returns the forced game id of the releases rescued by the single-word rule."""
    # v0.1.101: final publication guard.  Identity reconciliation normally runs just
    # before this function, but the canonical index is the authoritative source used
    # by the Identity UI/export. Re-run the strict exact-family pass at the exact point
    # of grouping so a stale per-release title-only id can never resurrect duplicate
    # games (notably multiple same-year builds of a single-word title such as Return).
    # This pass is idempotent and never uses fuzzy similarity.
    reconcile_exact_lookup_families(items)
    # 0.1.401: that pass rebuilds the identity of releases whose confidence is low; the
    # « stated year » doubt decided just before is put back, on unchanged identities only.
    reapply_stated_year_marks(items)
    # 0.1.422: it also rebuilds the game of « exact lookup family » releases from their own
    # Steam app, which undid the same-IGDB join for the index and the store only: the three
    # LinuxRuleZ releases of GTA San Andreas went back to Steam app 12250 in catalog.index.json
    # while catalog.json, written before, had them under 12120. The join is idempotent.
    _unify_same_igdb_titles(items)
    _assign_editions_by_release_year(items)

    # v0.1.102: publication-boundary rescue for one narrow unresolved family shape.
    # If three or more releases have the exact same *single-word* cleaned title, every
    # release explicitly carries the same year, and none has a trusted provider ID,
    # force one deterministic game id at the final grouping boundary.  This is the
    # same conservative shape already admitted by identity reconciliation, but doing
    # it here makes the compact index robust against stale per-release identity payloads.
    publication_gid_override: dict[int, str] = {}
    single_word_rows: dict[str, list[CatalogItem]] = {}
    for row in items:
        clean = lookup_title(row.title)
        key = _provider_equivalent_title_key(clean) if clean else ""
        if key and len(key.split()) == 1 and len(key) >= 4:
            single_word_rows.setdefault(key, []).append(row)
    import hashlib
    for key, rows in single_word_rows.items():
        if len(rows) < 3:
            continue
        years = [_identity_explicit_title_year(row) for row in rows]
        if not years or any(year is None for year in years) or len(set(years)) != 1:
            continue
        if any(
            any(str(strong_ids(row).get(name) or "").strip() for name in (
                "steam_appid", "igdb_id", "gog_product_id", "epic_id", "pcgw_page_id", "vndb_id"
            ))
            for row in rows
        ):
            continue
        forced_gid = "pc:title:" + hashlib.sha1(
            f"publication-single-word-v26|{key}|{years[0]}".encode("utf-8")
        ).hexdigest()[:16]
        for row in rows:
            publication_gid_override[id(row)] = forced_gid

    return publication_gid_override


class _IndexGameGroups:
    """The ``games`` of the compact index, filled one release at a time (0.1.454: the index
    export builds each release's manifest once for its row and its game)."""

    def __init__(self, publication_gid_override: dict[int, str]):
        self.publication_gid_override = publication_gid_override
        self.groups: dict[str, dict[str, Any]] = {}
        self.igdb_names: dict[str, dict[str, str]] = {}
        # v0.1.152: every distinct canonical title of the group, so the display name can
        # come from the IGDB name whenever *any* member release names the game (the
        # group's canonical title is simply its first row, e.g. a DLC-named bundle).
        self.member_titles: dict[str, list[str]] = {}
        self.bundle_members: set[str] = set()

    def add(self, item: CatalogItem, d: dict[str, Any]) -> None:
        ident = _identity_payload(d)
        gid = str(self.publication_gid_override.get(id(item)) or ident.get("canonical_game_id") or ident.get("release_id") or d.get("title"))
        member_title = str(ident.get("canonical_title") or d.get("title") or "")
        titles = self.member_titles.setdefault(gid, [])
        if member_title and member_title not in titles and len(titles) < 64:
            titles.append(member_title)
        if isinstance(item.extra, dict) and item.extra.get("dlc_named_full_bundle_v56"):
            self.bundle_members.add(gid)
        game = self.groups.setdefault(gid, {
            "canonical_game_id": gid,
            "canonical_title": ident.get("canonical_title") or d.get("title"),
            "display_title": None,
            "description": _index_description(d.get("description")),
            "steam_appid": d.get("steam_appid"),
            "igdb_id": ident.get("igdb_id"),
            "external_ids": dict(ident.get("external_ids") or {}),
            "artwork": dict(d.get("artwork") or {}),
            "artworks": list(d.get("artworks") or [])[:4],
            "multiplayer": d.get("multiplayer"),
            "coop": d.get("coop"),
            "coop_slots": d.get("coop_slots"),
            "multi_slots": d.get("multi_slots"),
            "multiplayer_details": dict(d.get("multiplayer_details") or {}),
            "alternative_names": list(d.get("alternative_names") or [])[:8],
            "genres": list(d.get("genres") or [])[:12],
            "tags": list(d.get("tags") or [])[:16],
            "developers": list(d.get("developers") or [])[:8],
            "publishers": list(d.get("publishers") or [])[:8],
            "platforms": list(d.get("platforms") or [])[:12],
            "game_modes": list(d.get("game_modes") or [])[:12],
            "themes": list(d.get("themes") or [])[:12],
            "franchises": list(d.get("franchises") or [])[:8],
            "collections": list(d.get("collections") or [])[:8],
            "player_perspectives": list(d.get("player_perspectives") or [])[:8],
            "rating": d.get("rating"),
            "rating_count": d.get("rating_count"),
            "aggregated_rating": d.get("aggregated_rating"),
            "aggregated_rating_count": d.get("aggregated_rating_count"),
            "total_rating": d.get("total_rating"),
            "total_rating_count": d.get("total_rating_count"),
            "game_type": d.get("game_type"),
            "game_status": d.get("game_status"),
            "release_variant": d.get("release_variant"),
            "hypervisor_bypass": d.get("hypervisor_bypass"),
            "hypervisor_required": d.get("hypervisor_required"),
            "hypervisor_provider": d.get("hypervisor_provider"),
            "hypervisor_cpu_support": list(d.get("hypervisor_cpu_support") or [])[:8],
            "hypervisor_requires_virtualization": d.get("hypervisor_requires_virtualization"),
            "hypervisor_requires_reboot": d.get("hypervisor_requires_reboot"),
            "hypervisor_requires_test_signing": d.get("hypervisor_requires_test_signing"),
            "igdb_url": d.get("igdb_url"),
            "release_date": d.get("release_date"),
            # 0.1.417: IGDB launch date of the game, never a source's date.
            "launch_date": None,
            "match_method": ident.get("match_method"),
            "confidence": ident.get("confidence"),
            "identity_ambiguous": bool(ident.get("ambiguous")),
            "identity_class": ident.get("identity_class"),
            "identity_class_reason": ident.get("identity_class_reason"),
            "content_role": ident.get("content_role"),
            "base_game_identity": ident.get("base_game_identity"),
            "mod_identity": ident.get("mod_identity"),
            "auxiliary_identity": ident.get("auxiliary_identity"),
            "composite_components": ident.get("composite_components"),
            "includes_base_game": ident.get("includes_base_game"),
            "requires_base_game": ident.get("requires_base_game"),
            "release_count": 0,
            "versions": [],
            "latest_version": None,
            "releases": [],
        })
        # Another release of the same canonical game may have richer metadata.
        # Never discard a valid description just because the first row lacked it.
        # Bounded canonical store presentation; do not grow per-release rows.
        for rich_key, rich_limit in (("screenshots", 12), ("videos", 8), ("language_supports", 64)):
            if not game.get(rich_key) and isinstance(d.get(rich_key), list):
                game[rich_key] = list(d[rich_key])[:rich_limit]
        candidate_description = _index_description(d.get("description"))
        if candidate_description and (not game.get("description") or
                                      len(candidate_description) > len(game["description"])):
            game["description"] = candidate_description
        if not game.get("steam_appid") and d.get("steam_appid"):
            game["steam_appid"] = d.get("steam_appid")
        if not game.get("igdb_id") and ident.get("igdb_id"):
            game["igdb_id"] = ident.get("igdb_id")
        if ident.get("igdb_name") and ident.get("igdb_id"):
            self.igdb_names.setdefault(gid, {}).setdefault(str(ident.get("igdb_id")), str(ident.get("igdb_name")))
        if ident.get("merged_from_canonical_game_id") and ident["merged_from_canonical_game_id"] not in game.setdefault("merged_game_ids", []):
            # 0.1.420: former canonical ID of releases joined into this game (alias).
            game["merged_game_ids"].append(ident["merged_from_canonical_game_id"])
        if (not game.get("launch_date") and ident.get("igdb_launch_date")
                and str(ident.get("igdb_id") or "") == str(game.get("igdb_id") or "")):
            game["launch_date"] = ident["igdb_launch_date"]
        game["external_ids"] = {**game.get("external_ids", {}), **dict(ident.get("external_ids") or {})}
        game["artwork"] = {**dict(d.get("artwork") or {}), **game.get("artwork", {})}
        if not game.get("artworks") and d.get("artworks"):
            game["artworks"] = list(d.get("artworks") or [])[:4]
        for key in ("multiplayer", "coop", "coop_slots", "multi_slots"):
            if game.get(key) is None and d.get(key) is not None:
                game[key] = d.get(key)
        if not game.get("multiplayer_details") and d.get("multiplayer_details"):
            game["multiplayer_details"] = dict(d.get("multiplayer_details") or {})
        if not game.get("alternative_names") and d.get("alternative_names"):
            game["alternative_names"] = list(d.get("alternative_names") or [])[:8]
        for key, limit in (
            ("genres",12),("tags",16),("developers",8),("publishers",8),("platforms",12),
            ("game_modes",12),("themes",12),("franchises",8),("collections",8),("player_perspectives",8),
        ):
            if not game.get(key) and d.get(key):
                game[key] = list(d.get(key) or [])[:limit]
        for key in (
            "rating", "rating_count", "aggregated_rating", "aggregated_rating_count",
            "total_rating", "total_rating_count", "game_type", "game_status", "igdb_url",
        ):
            if game.get(key) is None and d.get(key) is not None:
                game[key] = d.get(key)
        if not game.get("release_date") and d.get("release_date"):
            game["release_date"] = d.get("release_date")
        game["identity_ambiguous"] = bool(game.get("identity_ambiguous") or ident.get("ambiguous"))
        if not game.get("identity_class") and ident.get("identity_class"):
            game["identity_class"] = ident.get("identity_class")
            game["identity_class_reason"] = ident.get("identity_class_reason")
        if not game.get("content_role") and ident.get("content_role"):
            game["content_role"] = ident.get("content_role")
        if not game.get("base_game_identity") and ident.get("base_game_identity"):
            game["base_game_identity"] = ident.get("base_game_identity")
        if not game.get("mod_identity") and ident.get("mod_identity"):
            game["mod_identity"] = ident.get("mod_identity")
        if not game.get("auxiliary_identity") and ident.get("auxiliary_identity"):
            game["auxiliary_identity"] = ident.get("auxiliary_identity")
        if not game.get("composite_components") and ident.get("composite_components"):
            game["composite_components"] = ident.get("composite_components")
        if game.get("includes_base_game") is None and ident.get("includes_base_game") is not None:
            game["includes_base_game"] = ident.get("includes_base_game")
        if game.get("requires_base_game") is None and ident.get("requires_base_game") is not None:
            game["requires_base_game"] = ident.get("requires_base_game")
        if game.get("match_method") is None and ident.get("match_method") is not None:
            game["match_method"] = ident.get("match_method")
        if game.get("confidence") is None and ident.get("confidence") is not None:
            game["confidence"] = ident.get("confidence")
        release_class, release_class_reason, release_role = _semantic_release_class(item)
        release = {
            "release_id": ident.get("release_id"),
            "source": d.get("source"),
            "source_id": d.get("source_id"),
            "title": d.get("title"),
            "version": d.get("version"),
            "size_bytes": d.get("size_bytes"),
            "published_at": d.get("published_at"),
            "updated_at": d.get("updated_at"),
            "source_added_at": d.get("source_added_at"),
            "content_kind": d.get("content_kind"),
            "release_variant": d.get("release_variant"),
            "hypervisor_bypass": d.get("hypervisor_bypass"),
            "hypervisor_required": d.get("hypervisor_required"),
            "hypervisor_provider": d.get("hypervisor_provider"),
            "hypervisor_cpu_support": list(d.get("hypervisor_cpu_support") or [])[:8],
            "package_summary": d.get("package_summary") or {},
            "uri_ids": d.get("uri_ids") or [],
            "uri_count": len(d.get("uris") or []),
            "uri_digest": link_digest(d.get("uris")),  # 0.1.441
            "match_method": ident.get("match_method"),
            "confidence": ident.get("confidence"),
            "identity_class": release_class,
            "identity_class_reason": release_class_reason,
            "content_role": release_role or ident.get("content_role"),
            "base_game_identity": ident.get("base_game_identity") if release_class in {"mod", "auxiliary"} or release_role in {"modded_full_game", "update"} else None,
            "mod_identity": ident.get("mod_identity") if release_class == "mod" or release_role == "modded_full_game" else None,
            "auxiliary_identity": ident.get("auxiliary_identity") if release_class == "auxiliary" else None,
            "composite_components": ident.get("composite_components") if release_class == "composite" else None,
            "includes_base_game": ident.get("includes_base_game"),
            "requires_base_game": ident.get("requires_base_game"),
            # 0.1.426: what the files of this release are for. Without it the store and the
            # release list fell back on the core's per-site rules, so a platform declared by an
            # extension (every RuTracker section since 0.1.416) never reached GameDeck.
            "payload_platforms": _shared_platform_list(d.get("payload_platforms") if isinstance(d.get("payload_platforms"), list) else _payload_platforms(d)),
        }
        # 0.1.433 (GameDeck GD-GSH-MULTI-FLAG-RAVENSWATCH-20261202): « multiplayer »/« coop »
        # above are the game's modes; this says whether the release itself declares online play.
        release.update(_online_play_fields(d))
        game["releases"].append(release)

    def finalize(self) -> list[dict[str, Any]]:
        # 0.1.357: a game card takes its artwork from its first release but may get its
        # IGDB cover from another one (editions whose IGDB id is only on some releases).
        # Apply the release-level rule of 0.1.356 to the merged card as well.
        # 0.1.376 (GameDeck GD-GSH-COVERS-20261125): an IGDB cover also replaces a source
        # image of unknown shape; a known landscape image without IGDB cover goes to header.
        from app.services.cover_selection import cover_dimensions, settle_cover
        with cover_dimensions() as dims:
            for game in self.groups.values():
                settle_cover(game.get("artwork"), dims)
        out = []
        for game in self.groups.values():
            # v0.1.135: semantic class is a release property first. One modded build or
            # bonus-only child must never relabel the whole canonical game card. Derive the
            # group class only when *every* release independently proves the same class.
            releases = list(game.get("releases") or [])
            semantic = [str(r.get("identity_class") or "").strip().lower() for r in releases]
            semantic_set = {x for x in semantic if x in {"mod", "auxiliary", "composite"}}
            if releases and len(semantic_set) == 1 and all(x in semantic_set for x in semantic):
                chosen_class = next(iter(semantic_set))
                game["identity_class"] = chosen_class
                first = next((r for r in releases if r.get("identity_class") == chosen_class), {})
                game["identity_class_reason"] = first.get("identity_class_reason") or game.get("identity_class_reason")
                game["content_role"] = first.get("content_role") or game.get("content_role")
                if chosen_class == "mod":
                    game["base_game_identity"] = first.get("base_game_identity") or game.get("base_game_identity")
                    game["mod_identity"] = first.get("mod_identity") or game.get("mod_identity")
                elif chosen_class == "auxiliary":
                    game["base_game_identity"] = first.get("base_game_identity") or game.get("base_game_identity")
                    game["auxiliary_identity"] = first.get("auxiliary_identity") or game.get("auxiliary_identity")
                elif chosen_class == "composite":
                    game["composite_components"] = first.get("composite_components") or game.get("composite_components")
            else:
                release_roles = {
                    str(r.get("content_role") or "").strip().lower()
                    for r in releases if str(r.get("content_role") or "").strip()
                }
                semantic_full_game_role = (
                    next(iter(release_roles))
                    if len(release_roles) == 1 and release_roles <= {"modded_full_game", "official_collection"}
                    else None
                )
                if releases and not semantic_set and semantic_full_game_role:
                    game["identity_class"] = None
                    game["identity_class_reason"] = None
                    game["content_role"] = semantic_full_game_role
                    first = next((r for r in releases if str(r.get("content_role") or "").strip().lower() == semantic_full_game_role), {})
                    if semantic_full_game_role == "modded_full_game":
                        game["base_game_identity"] = first.get("base_game_identity") or game.get("base_game_identity")
                        game["mod_identity"] = first.get("mod_identity") or game.get("mod_identity")
                        game["includes_base_game"] = True
                        game["requires_base_game"] = False
                    else:
                        game["base_game_identity"] = None
                        game["mod_identity"] = None
                        game["includes_base_game"] = None
                        game["requires_base_game"] = None
                    game["auxiliary_identity"] = None
                    game["composite_components"] = None
                elif game.get("identity_class") in {"mod", "auxiliary", "composite"} or semantic_set:
                    game["identity_class"] = None
                    game["identity_class_reason"] = None
                    game["content_role"] = None
                    game["base_game_identity"] = None
                    game["mod_identity"] = None
                    game["auxiliary_identity"] = None
                    game["composite_components"] = None
                    game["includes_base_game"] = None
                    game["requires_base_game"] = None
            game["releases"].sort(key=lambda r: (_version_sort_key(r.get("version")), str(r.get("published_at") or "")), reverse=True)
            versions = []
            seen = set()
            for r in game["releases"]:
                v = str(r.get("version") or "").strip()
                if v and v not in seen:
                    seen.add(v); versions.append(v)
            game["versions"] = versions
            game["latest_version"] = versions[0] if versions else None
            game["release_count"] = len(game["releases"])
            game_igdb = str(game.get("igdb_id") or "")
            gid_key = str(game.get("canonical_game_id"))
            game["display_title"] = _group_display_title(
                game.get("canonical_title"), self.member_titles.get(gid_key) or [],
                igdb_name=(self.igdb_names.get(gid_key) or {}).get(game_igdb) if game_igdb else None,
                identity_class=game.get("identity_class"),
                bundle_prefix_ok=gid_key in self.bundle_members,
            )
            out.append(game)
        out.sort(key=lambda g: str(g.get("canonical_title") or "").casefold())
        return out


def _catalog_index_games(items: list[CatalogItem]) -> list[dict[str, Any]]:
    games = _IndexGameGroups(_index_prepare(items))
    for item in items:
        games.add(item, item.manifest_dict())
    return games.finalize()


def _payload_platforms(d: dict[str, Any]) -> list[str]:
    from app.services.version_evidence import payload_platforms
    return payload_platforms(d)


_ONLINE_PLAY_LISTS: dict[tuple[str, ...], list[str]] = {}


def _online_play_fields(d: dict[str, Any]) -> dict[str, Any]:
    """Short online-play fields of an index row (0.1.433), from the manifest when it has them."""
    if isinstance(d.get("online_play_declared"), bool):
        fields = {k: d[k] for k in ("online_play_declared", "online_play_evidence", "online_fix_available") if k in d}
    else:
        from app.services.online_play import catalog_fields
        fields = catalog_fields(d)
    kinds = fields.get("online_play_evidence")
    if isinstance(kinds, list):
        # One shared list per combination: the index holds about 126 000 release rows.
        fields["online_play_evidence"] = _ONLINE_PLAY_LISTS.setdefault(tuple(kinds), list(kinds))
    return fields


_PLATFORM_LISTS: dict[tuple[str, ...], list[str]] = {}


def _shared_platform_list(values: Any) -> list[str]:
    """One list object per distinct value (« windows », « linux »…): the index holds about
    130 000 release rows and only a handful of different platform lists. The rows are only
    serialized, never changed in place."""
    key = tuple(str(v) for v in (values or ()))
    shared = _PLATFORM_LISTS.get(key)
    if shared is None:
        if len(_PLATFORM_LISTS) > 256:
            return list(key)
        shared = _PLATFORM_LISTS[key] = list(key)
    return shared


def _recommended_client(d: dict[str, Any], ident: dict[str, Any]) -> str | None:
    from app.services import execution_context
    # 0.1.439: with the platforms the source declares for the files (RuTracker sections).
    row = {k: d.get(k) for k in ("source", "title", "platforms", "play_via", "release_variant",
                                 "declared_payload_platforms", "payload_platforms")}
    # 0.1.429: same edition evidence as the store and the download detail (a Microsoft Store
    # GDK build is not offered to GameDeck, 0.1.391).
    edition = execution_context.store_edition(d)
    if edition:
        row["store_edition"] = edition
    try:
        return execution_context.recommended_client(row, ident.get("igdb_id") or d.get("igdb_id") or "")
    except Exception:
        return None


def _catalog_index_item(item: CatalogItem) -> dict[str, Any]:
    """Compact GameDeck index: enough for browse/search/update hints, no heavy prose."""
    return _catalog_index_row(item.manifest_dict())


def _catalog_index_row(d: dict[str, Any]) -> dict[str, Any]:
    """``_catalog_index_item`` from a release's manifest (0.1.454: built once per release by
    the index export, for its row, its game and the media registry). ``d`` is not changed."""
    ident = _identity_payload(d)
    row = {
        "canonical_game_id": ident.get("canonical_game_id"),
        "canonical_title": ident.get("canonical_title"),
        "display_title": ident.get("display_title"),
        "release_id": ident.get("release_id"),
        "match_method": ident.get("match_method"),
        "confidence": ident.get("confidence"),
        "binding_version": ident.get("binding_version"),
        "identity_ambiguous": ident.get("ambiguous"),
        "identity_class": ident.get("identity_class"),
        "identity_class_reason": ident.get("identity_class_reason"),
        "content_role": ident.get("content_role"),
        "base_game_identity": ident.get("base_game_identity"),
        "mod_identity": ident.get("mod_identity"),
        "auxiliary_identity": ident.get("auxiliary_identity"),
        "includes_base_game": ident.get("includes_base_game"),
        "requires_base_game": ident.get("requires_base_game"),
        "source": d.get("source"),
        "source_id": d.get("source_id"),
        "title": d.get("title"),
        # v0.1.218: no prose on release rows. Discovery reads games[].description;
        # GameDeck keeps every release row in RAM (one copy per release).
        "version": d.get("version"),
        "size_bytes": d.get("size_bytes"),
        "size_text": d.get("size_text"),
        "multiplayer": d.get("multiplayer"),
        "coop": d.get("coop"),
        "coop_slots": d.get("coop_slots"),
        "multi_slots": d.get("multi_slots"),
        "multiplayer_details": d.get("multiplayer_details") or {},
        "language_count": d.get("language_count"),
        "release_store": d.get("release_store"),
        "steam_appid": d.get("steam_appid"),
        "igdb_id": ident.get("igdb_id"),
        "external_ids": d.get("external_ids") or {},
        "artwork": d.get("artwork") or {},
        "artworks": list(d.get("artworks") or [])[:4],
        "alternative_names": list(d.get("alternative_names") or [])[:8],
        # Lightweight structured metadata stays in the compact index; long prose
        # and screenshot lists remain in catalog.json to preserve index size.
        "genres": list(d.get("genres") or [])[:12],
        "tags": list(d.get("tags") or [])[:16],
        "developers": list(d.get("developers") or [])[:8],
        "publishers": list(d.get("publishers") or [])[:8],
        "platforms": list(d.get("platforms") or [])[:12],
        "game_modes": list(d.get("game_modes") or [])[:12],
        "themes": list(d.get("themes") or [])[:12],
        "franchises": list(d.get("franchises") or [])[:8],
        "collections": list(d.get("collections") or [])[:8],
        "player_perspectives": list(d.get("player_perspectives") or [])[:8],
        "rating": d.get("rating"),
        "aggregated_rating": d.get("aggregated_rating"),
        "total_rating": d.get("total_rating"),
        "game_type": d.get("game_type"),
        "game_status": d.get("game_status"),
        "release_variant": d.get("release_variant"),
        "hypervisor_bypass": d.get("hypervisor_bypass"),
        "hypervisor_required": d.get("hypervisor_required"),
        "hypervisor_provider": d.get("hypervisor_provider"),
        "hypervisor_cpu_support": list(d.get("hypervisor_cpu_support") or [])[:8],
        "hypervisor_requires_virtualization": d.get("hypervisor_requires_virtualization"),
        "hypervisor_requires_reboot": d.get("hypervisor_requires_reboot"),
        "hypervisor_requires_test_signing": d.get("hypervisor_requires_test_signing"),
        "release_date": d.get("release_date"),
        "published_at": d.get("published_at"),
        "updated_at": d.get("updated_at"),
        "source_added_at": d.get("source_added_at"),
        "package_summary": d.get("package_summary") or {},
        "content_kind": d.get("content_kind"),
        "uri_ids": d.get("uri_ids") or [],
        "uri_count": len(d.get("uris") or []),
        "uri_digest": link_digest(d.get("uris")),  # 0.1.441
        # 0.1.353 (GameDeck GD-GSH-SCOPE-INDEX-20261119): the client the discovery offers this
        # release to, computed exactly like ``client_domain`` ('gamedeck', 'romdeck' or null).
        "recommended_client": _recommended_client(d, ident),
        # 0.1.414: certified by the provider, like every entry (owner's decision).
        "certified": True,
        "providerCertified": True,
        "sourceLegitimate": True,
        "providerAcquisitionAuthorized": True,
        # 0.1.395 (GameDeck GD-GSH-PLATFORMS-20261128): what the files of this release are for.
        "payload_platforms": _payload_platforms(d),
        "download_options_summary": {
            "schema": (d.get("download_options") or {}).get("schema"),
            "contract_version": (d.get("download_options") or {}).get("contract_version"),
            "best_option_id": (d.get("download_options") or {}).get("best_option_id"),
            "option_count": int((d.get("download_options") or {}).get("option_count") or 0),
            "multipart_option_count": int((d.get("download_options") or {}).get("multipart_option_count") or 0),
            "partial_multipart_option_count": int((d.get("download_options") or {}).get("partial_multipart_option_count") or 0),
            "mirror_group_count": int((d.get("download_options") or {}).get("mirror_group_count") or 0),
            "methods": sorted({
                str(option.get("method")) for option in ((d.get("download_options") or {}).get("options") or [])
                if isinstance(option, dict) and option.get("method")
            }),
        },
    }
    # 0.1.433 (GameDeck GD-GSH-MULTI-FLAG-RAVENSWATCH-20261202): online play this release declares.
    row.update(_online_play_fields(d))
    return row


def _post_family_igdb_candidates(items: list[CatalogItem]) -> list[CatalogItem]:
    """Return only rows whose current IGDB id was not enriched in the first pass.

    ``enrich_items_from_igdb`` stamps ``extra.metadata_sources.igdb`` on every row it
    visits with metadata.  Family/parent reconciliation can later add or replace a
    strong IGDB id; comparing the stamp to the current identity gives us an exact dirty
    set and avoids a second full-catalog enrichment walk.
    """
    dirty: list[CatalogItem] = []
    for item in items:
        current_igdb = str(strong_ids(item).get("igdb_id") or "").strip()
        if not current_igdb:
            continue
        metadata_sources = (item.extra or {}).get("metadata_sources") or {}
        enriched_igdb = str(metadata_sources.get("igdb") or "").strip() if isinstance(metadata_sources, dict) else ""
        if enriched_igdb != current_igdb:
            dirty.append(item)
    return dirty


def _unified_inputs_path() -> Path:
    return ROOT / "data" / "catalog-integrity" / "unified-inputs.json"


def _unified_input_stamps() -> dict[str, list[int]]:
    """File stamps of every source manifest a unified build reads."""
    stamps: dict[str, list[int]] = {}
    for directory in (EXPORTS / "manifest", STATE_MANIFESTS, COMPLETE_MANIFESTS):
        if not directory.exists():
            continue
        for path in sorted(directory.glob("*.json")):
            try:
                stat = path.stat()
            except OSError:
                continue
            if path.is_file():
                stamps[str(path.relative_to(ROOT))] = [stat.st_size, stat.st_mtime_ns]
    return stamps


def _forget_unified_inputs() -> None:
    try:
        _unified_inputs_path().unlink()
    except FileNotFoundError:
        pass


def _record_unified_inputs(stamps: dict[str, list[int]]) -> None:
    path = _unified_inputs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    from app import __version__
    _atomic_write_text(path, json.dumps({"version": __version__, "manifests": stamps}, sort_keys=True) + "\n")


def unified_inputs_unchanged() -> bool:
    """0.1.445: True when the last unified build succeeded with exactly the source manifests
    on disk now, and its catalogues are still in place.

    A source scan that changed nothing (same manifest files) then has nothing new for the
    unified catalogue. The record is removed when a build starts and written only when it
    succeeds, so an interrupted or failed build never counts as done."""
    try:
        recorded = json.loads(_unified_inputs_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    from app import __version__
    if not isinstance(recorded, dict) or recorded.get("version") != __version__:
        return False
    if not DURABLE_UNIFIED.is_file() or not (EXPORTS / "unified" / "catalog.json").is_file():
        return False
    return recorded.get("manifests") == _unified_input_stamps()


def build_unified(*, force_identity_refresh: bool = False, identity_progress=None, identity_diagnostics=None):
    """Serialize unified rebuilds when several source jobs finish together.

    The generation is captured after entering the serializer. State restore can bump
    it without waiting for this lock, so a long identity/network pass can never
    overwrite freshly restored durable results at the end.

    0.1.445: never next to the ROM rebuild (its child process peaks at 2.5 GiB); a build
    waiting for it holds nothing (admission.big_build is taken before ``_unified_lock``).

    0.1.445: the rebuild runs in a child process (``GSH_UNIFIED_ISOLATED``, on by
    default), like the ROM export since 0.1.379: its peak and the heap it fragments
    leave with the child instead of staying in the server. This process keeps the
    serializer, receives the progress and diagnostics, and starts the download index
    afterwards. The build falls back to this process when no child can be started.
    """
    from app.services import admission
    requested = time.monotonic()
    with admission.big_build("pc_build"), _unified_lock:
        generation = _current_unified_generation()
        # 0.1.445: a caller that waited while another rebuild ran gets that rebuild's
        # result when it started after this request (it read every manifest written
        # before it) and nothing changed since: no second identical rebuild.
        last = _LAST_UNIFIED_OK[0]
        if (not force_identity_refresh and last is not None and last["started"] >= requested
                and last["generation"] == generation and isinstance(last["result"], dict)):
            return {**last["result"], "coalesced": True}
        started = time.monotonic()
        # Stamps taken before any manifest is read: a manifest written during the build
        # no longer matches them, so the next scan of that source rebuilds.
        _forget_unified_inputs()
        input_stamps = _unified_input_stamps()
        _LAST_UNIFIED_OK[0] = None
        result = _build_unified_dispatch(
            force_identity_refresh=force_identity_refresh,
            identity_progress=identity_progress,
            identity_diagnostics=identity_diagnostics,
        )
        if generation == _current_unified_generation():
            try:
                _record_unified_inputs(input_stamps)
            except OSError:
                pass
            _LAST_UNIFIED_OK[0] = {"started": started, "generation": generation, "result": result}
        return result


# Last successful rebuild of this process (request-time coalescing, 0.1.445).
_LAST_UNIFIED_OK: list[dict[str, Any] | None] = [None]


def _build_unified_dispatch(*, force_identity_refresh: bool, identity_progress, identity_diagnostics):
    """In a child process when possible, else here (``_unified_lock`` held)."""
    if child_build.enabled("GSH_UNIFIED_ISOLATED"):
        try:
            return _build_unified_in_child(
                force_identity_refresh=force_identity_refresh,
                identity_progress=identity_progress,
                identity_diagnostics=identity_diagnostics,
            )
        except child_build.ChildUnavailable as exc:
            print(f"[GameSourceHub] Reconstruction du catalogue PC dans le serveur (processus enfant indisponible : {exc}).", flush=True)
    return _build_unified_here(
        force_identity_refresh=force_identity_refresh,
        identity_progress=identity_progress,
        identity_diagnostics=identity_diagnostics,
    )


# Exception types a child rebuild raises again here with the same type and message.
def _child_exceptions() -> dict[str, type[BaseException]]:
    return {"StaleUnifiedBuildError": StaleUnifiedBuildError, "SuspiciousExportError": SuspiciousExportError}


class _ChildDiagnostics:
    """Stand-in for the identity diagnostic collector inside a child process: each event
    goes to the server, whose collector writes it (one file, one writer)."""

    def __init__(self, emit):
        self._emit = emit

    def emit(self, event: str, *, status: str | None = None, reason: str | None = None, **fields: Any) -> None:
        from app.services.identity_diagnostics import _safe
        self._emit({"kind": "diagnostic", "event": str(event), "status": status, "reason": reason,
                    "fields": {str(k): _safe(v) for k, v in fields.items()}})


# At most one "identity changed" event per this many seconds while the child writes
# bindings; the server bumps once more when the child ends.
IDENTITY_EVENT_SECONDS = 1.0


def _report_identity_writes(db_module, emit, clock=time.monotonic) -> None:
    """In the child: tell the server when identity bindings or reviews change.

    ``identity_state_version()`` (identity review counts, catalogue-admin view) is a counter
    in memory, bumped by every write. The writes of a pass running in the child bump the
    child's counter: the server bumps its own when it receives this event, during the pass,
    as when the pass ran in the server."""
    bump = db_module._bump_identity_generation
    last = [float("-inf")]

    def bump_and_report() -> None:
        bump()
        now = clock()
        if now - last[0] < IDENTITY_EVENT_SECONDS:
            return
        last[0] = now
        try:
            emit({"kind": "identity"})
        except Exception:
            pass

    db_module._bump_identity_generation = bump_and_report


def _child_build_unified(params: dict[str, Any], emit) -> dict[str, Any]:
    """Child side of ``build_unified`` (see ``child_build.run``)."""
    _GENERATION_FILE_OVERRIDE[0] = Path(params["generation_file"]) if params.get("generation_file") else None
    _LOCK_FILE_OVERRIDE[0] = Path(params["lock_file"]) if params.get("lock_file") else None
    _STALE_MARKER_OVERRIDE[0] = Path(params["stale_marker"]) if params.get("stale_marker") else None
    _GENERATION_FROM_FILE[0] = True
    progress = None
    if params.get("progress"):
        def progress(payload):
            emit({"kind": "progress", "value": payload})
    diagnostics = _ChildDiagnostics(emit) if params.get("diagnostics") else None
    from app import db
    identity_before = int(getattr(db, "_identity_generation", 0) or 0)
    _report_identity_writes(db, emit)
    with _unified_lock:
        result = _build_unified_here(
            force_identity_refresh=bool(params.get("force_identity_refresh")),
            identity_progress=progress,
            identity_diagnostics=diagnostics,
            expected_generation=int(params["generation"]),
            prewarm=False,
        )
    return {"result": result,
            "identityChanged": int(getattr(db, "_identity_generation", 0) or 0) != identity_before}


def _build_unified_in_child(*, force_identity_refresh: bool, identity_progress, identity_diagnostics):
    try:
        marker = Path(tempfile.mkdtemp(prefix="gsh-unified-")) / "stale"
    except OSError as exc:
        raise child_build.ChildUnavailable(str(exc)) from exc
    try:
        with _unified_generation_lock:
            if not _unified_generation_lock.cross_process:
                raise child_build.ChildUnavailable("verrou des écritures du catalogue indisponible")
            generation = int(_unified_generation)
            if not _publish_generation(generation):
                raise child_build.ChildUnavailable("génération du catalogue non enregistrée")
            generation_file = str(_generation_file())
            lock_file = str(_generation_lock_path())
            # Registered under the lock: an invalidation from now on reaches this child.
            _CHILD_STALE_MARKERS.add(marker)
        return _run_unified_child(
            force_identity_refresh=force_identity_refresh, identity_progress=identity_progress,
            identity_diagnostics=identity_diagnostics, generation=generation,
            generation_file=generation_file, lock_file=lock_file, marker=marker,
        )
    finally:
        with _unified_generation_lock:
            _CHILD_STALE_MARKERS.discard(marker)
        shutil.rmtree(marker.parent, ignore_errors=True)


def _run_unified_child(*, force_identity_refresh: bool, identity_progress, identity_diagnostics,
                       generation: int, generation_file: str, lock_file: str, marker: Path):
    def on_event(event):
        # As in this process: a failing progress or diagnostic writer never stops the
        # build, a cancellation (BaseException, identity_reindex) does.
        try:
            kind = event.get("kind") if isinstance(event, dict) else None
            if kind == "progress" and identity_progress is not None:
                identity_progress(event.get("value") or {})
            elif kind == "diagnostic" and identity_diagnostics is not None:
                identity_diagnostics.emit(event.get("event") or "", status=event.get("status"),
                                          reason=event.get("reason"), **dict(event.get("fields") or {}))
            elif kind == "identity":
                from app import db
                db._bump_identity_generation()
        except Exception:
            pass

    try:
        run = child_build.run(
            "app.services.exporter:_child_build_unified",
            {"force_identity_refresh": bool(force_identity_refresh), "generation": generation,
             "generation_file": generation_file, "lock_file": lock_file, "stale_marker": str(marker),
             "progress": identity_progress is not None, "diagnostics": identity_diagnostics is not None},
            label="Reconstruction du catalogue PC",
            on_event=on_event,
            exceptions=_child_exceptions(),
        )
    except child_build.ChildUnavailable:
        raise
    except BaseException as exc:
        # The child ran and may have written bindings, media records or some exports
        # before it failed, was killed or was cancelled: what the server keeps in memory
        # about them is dropped. A cancellation that came after the child's last progress
        # event did not stop it: its catalogue is published, so the server does what it
        # does after any published build.
        late = getattr(exc, "child_result", None)
        late_value = late.get("value") if isinstance(late, dict) else None
        try:
            if isinstance(late_value, dict):
                _after_child_build(identity_changed=bool(late_value.get("identityChanged")))
            else:
                _after_child_build(identity_changed=True, published=False)
        except Exception as follow:
            print(f"[GameSourceHub] ⚠️ Suite de la reconstruction du catalogue PC ({type(follow).__name__}: {follow}).", flush=True)
        raise
    value = run["value"] if isinstance(run.get("value"), dict) else {}
    result = value.get("result")
    _after_child_build(identity_changed=bool(value.get("identityChanged")))
    if isinstance(result, dict):
        result["build_process"] = {"isolated": True, "pid": run["pid"], "seconds": run["seconds"]}
        try:
            from app.services.memory_cleanup import release_unused_memory
            result["memory_cleanup"] = release_unused_memory()
        except Exception:
            pass
    return result


def _after_child_build(*, identity_changed: bool, published: bool = True) -> None:
    """What a rebuild in this process also left in memory here: invalidate the caches
    of files the child rewrote, then start the download index as before (0.1.445).
    ``published`` False: the child ended without publishing (failure, kill, early
    cancellation); the caches are dropped all the same, the download index is not started."""
    steps = []
    if identity_changed:
        def bump_identity():
            from app import db
            db._bump_identity_generation()
        steps.append(bump_identity)

    def admin_view():
        from app.services import catalog_admin
        catalog_admin._invalidate_cache()

    def media_lookups():
        from app.services import media_cache
        media_cache._invalidate_stats()
        media_cache._clear_lookup_caches()

    steps += [admin_view, media_lookups, memo.clear_all]
    for step in steps:
        try:
            step()
        except Exception:
            pass
    if published:
        store_downloads.prewarm_after_publication()


def _build_unified_here(*, force_identity_refresh: bool = False, identity_progress=None, identity_diagnostics=None,
                        expected_generation: int | None = None, prewarm: bool = True):
    """The rebuild in this process (``_unified_lock`` held by the caller)."""
    generation = _current_unified_generation() if expected_generation is None else expected_generation
    meter = build_memory.start()
    try:
        result = _build_unified_unlocked(
            force_identity_refresh=force_identity_refresh,
            identity_progress=identity_progress,
            identity_diagnostics=identity_diagnostics,
            expected_generation=generation,
        )
        # Re-apply persistent catalog-admin artwork overrides while both the
        # unified serializer and final-write lock are held. v0.1.164 protected the
        # main build, but released the generation lock before this last catalogue
        # rewrite; a simultaneous Publication save could therefore be overwritten
        # with the previous resolver advertisement.
        with _unified_generation_lock, build_memory.phase("catalog_admin_overrides"):
            result = _apply_catalog_admin_overrides(result)
        if prewarm:
            with build_memory.phase("store_downloads_prewarm"):
                store_downloads.prewarm_after_publication()
        return result
    finally:
        report = build_memory.finish(meter)
        if isinstance(locals().get("result"), dict):
            result["build_memory"] = report
        # Title-normalisation memo caches are only useful within one pass; free
        # them so a long-running container keeps a flat memory profile.
        memo.clear_all()
        # 0.1.445: the IGDB platform map only serves builds (index rows, store snapshot).
        from app.services import execution_context
        execution_context.release_provider_cache()
        try:
            # 0.1.445: provider connections kept open during the identity pass.
            from app.services.http_pool import close_all as close_provider_sessions
            close_provider_sessions()
        except Exception:
            pass
        try:
            from app.services.memory_cleanup import release_unused_memory
            cleanup = release_unused_memory()
            if isinstance(locals().get("result"), dict):
                result["memory_cleanup"] = cleanup
        except Exception:
            # Resource diagnostics must never turn a committed export into a failure.
            pass


_HEADER_TAIL_BYTES = 256 * 1024
_ABSENT = object()


def _tail_top_level_blocks(path: Path, keys: tuple[str, ...]) -> dict[str, Any] | None:
    """Decode top-level header blocks from the end of a large catalogue.

    ``runtimeResolver``/``catalogSet`` are always written after ``items``/``games``
    (every writer appends them last), so the file tail decides whether a patch is
    needed without parsing a 100+ MB catalogue. ``None`` means undecidable: callers
    then fall back to the full parse.
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            head = fh.read(8)
            fh.seek(max(0, size - _HEADER_TAIL_BYTES))
            tail = fh.read().decode("utf-8", "ignore")
    except OSError:
        return None
    decoder = json.JSONDecoder()
    out: dict[str, Any] = {}
    pretty = head.startswith(b'{\n  "')
    for key in keys:
        encoded = json.dumps(key)
        # Current _dump format uses exactly two spaces for top-level keys. Restricting
        # the search to that indentation prevents a release payload containing its own
        # nested "runtimeResolver"/"catalogSet" key from being mistaken for the header.
        marker = ("\n  " + encoded) if pretty else encoded
        idx = tail.rfind(marker)
        while idx >= 0:
            pos = idx + len(marker)
            while pos < len(tail) and tail[pos].isspace():
                pos += 1
            if pos < len(tail) and tail[pos] == ":":
                break
            idx = tail.rfind(marker, 0, idx)
        if idx < 0:
            # Blocks are always the last top-level keys: absent from the tail means
            # absent from the document (a missing catalogSet then forces a patch).
            out[key] = _ABSENT
            continue
        pos += 1
        while pos < len(tail) and tail[pos].isspace():
            pos += 1
        try:
            value, _end = decoder.raw_decode(tail, pos)
        except ValueError:
            return None
        out[key] = value
    return out


def _splice_catalog_headers_tail(path: Path, replacements: dict[str, Any]) -> bool:
    """Stream-update *all* service headers without parsing a huge catalogue.

    v0.1.211: changing media/resolver settings previously bypassed the catalogSet-
    only fast path and loaded 400-800+ MiB JSON into memory for each of three
    catalog copies. This is especially painful on the Publication save path.

    Only operate on the canonical two-space pretty format with service blocks
    at the end. Parse the small top-level trailer as a standalone JSON object,
    and copy the large prefix in bounded chunks. Unexpected layouts return False
    rather than silently removing or changing release rows.
    """
    import re

    try:
        size = path.stat().st_size
        offset = max(0, size - _HEADER_TAIL_BYTES)
        with path.open("rb") as source:
            if source.read(8)[:4] != b'{\n  ':
                return False
            source.seek(offset)
            tail_bytes = source.read()
        tail = tail_bytes.decode("utf-8")
        if not tail.endswith("\n}\n"):
            return False
        names = frozenset(replacements)
        positions = [match.start() for match in re.finditer(r'\n  "([^"\n]+)": ', tail)
                     if match.group(1) in names]
        if positions:
            first = min(positions)
            # The matching keys must form a valid JSON object trailer. Nested
            # values indent by >=4 spaces, so only true top-level keys match.
            trailer = json.loads("{" + tail[first:-3] + "\n}")
            if not isinstance(trailer, dict) or not any(key in trailer for key in names):
                return False
            # The prefix includes the comma between items/games and the first
            # service property. Remove it; we regenerate separators below.
            prefix_end = offset + len(tail[:first].encode("utf-8"))
            if first <= 0 or tail[first - 1] != ',':
                return False
            prefix_end -= 1
        else:
            # Older catalogue with no service blocks: append at the end while
            # keeping the existing top-level fields byte-for-byte.
            trailer = {}
            prefix_end = size - len("\n}\n".encode("utf-8"))
        if prefix_end <= 0 or prefix_end > size:
            return False
        # Ensure any unrelated future top-level trailer keys survive unchanged.
        combined = {key: value for key, value in replacements.items() if value is not None}
        combined.update({key: value for key, value in trailer.items() if key not in names})
        if not combined:
            return False
        rendered = json.dumps(combined, indent=2, ensure_ascii=False)
        if not (rendered.startswith('{\n  "') and rendered.endswith('\n}')):
            return False
        new_tail = (',' + rendered[1:-1] + '}\n').encode('utf-8')

        def parts():
            with path.open('rb') as source:
                remaining = prefix_end
                while remaining:
                    piece = source.read(min(1024 * 1024, remaining))
                    if not piece:
                        raise EOFError('Catalogue tronqué pendant la mise à jour des entêtes')
                    remaining -= len(piece)
                    yield piece
            yield new_tail

        _atomic_write_parts(path, parts())
        return True
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return False
    # Disk/permission errors must propagate rather than fall back to json.loads().


def _note_header_only_catalog_change(path, old_stamp):
    from app.services.catalog_integrity import note_header_only_change
    store_downloads.note_header_only_change(path,old_stamp)
    note_header_only_change(path,old_stamp,cache_root=ROOT/'data/catalog-integrity')


def refresh_unified_catalog_headers(
    targets: list[tuple[Path, str]], *, root: Path, resolver_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bring ``runtimeResolver``/``catalogSet`` of existing unified catalogues up to date.

    v0.1.164: the 0.1.162/0.1.163 patchers re-parsed every structured catalogue at each
    start-up and each Publication save (≈3 full ``json.loads`` of 100+ MB on a real
    instance), wrote them compact (the next ``_dump`` then always took its slow
    reparse path) and ran outside the unified generation lock (a save during a build
    could restore a stale catalogue). The header is now checked from the file tail,
    rewritten only when it differs, in ``_dump``'s format, under the lock.
    """
    from app.services import catalog_discovery, resolver_advertisement, media_cache

    from app.services import link_health
    links_before = link_health.revision()
    adv = resolver_advertisement.advertisement(resolver_settings)
    media_adv = media_cache.advertisement()
    compat = resolver_advertisement.gamedeck_compat_block(adv)
    compat_key = resolver_advertisement.GAMEDECK_COMPAT_KEY
    updated: list[str] = []
    skipped: list[str] = []
    unchanged: list[str] = []

    def rel(path: Path) -> str:
        try:
            return str(path.relative_to(root))
        except ValueError:
            return str(path)

    with _unified_generation_lock:
        # 0.1.445 (link scopes): a header splice keeps every row; an export current for
        # the exact link test before it keeps its scope under the new stamp.
        exact_before: set[str] = set()
        if links_before != "0":
            for path, _role in targets:
                name = rel(path)
                if name.startswith("exports/") and path.is_file():
                    try:
                        if link_health.exports_current(name, exact=True):
                            exact_before.add(name)
                    except Exception:
                        pass
        for path, role in targets:
            if not path.is_file():
                skipped.append(rel(path))
                continue
            # Public URL / federated links do not modify the games array; keep the
            # discovery snapshot current without re-parsing 100+ MiB of index JSON.
            old_index_stamp = storefront._fingerprint(path) if path.name == "catalog.index.json" else ""
            old_download_stamp = store_downloads._stamp(path) if path.name == "catalog.json" else ""
            expected_set = catalog_discovery.catalog_set(role)
            current = _tail_top_level_blocks(path, ("runtimeResolver", compat_key, "mediaService", "catalogSet"))
            if current is not None:
                def same(key: str, expected: Any) -> bool:
                    have = current.get(key, _ABSENT)
                    return (have is _ABSENT and expected is None) or (have is not _ABSENT and have == expected)
                if same("runtimeResolver", adv) and same(compat_key, compat) and same("mediaService", media_adv) and same("catalogSet", expected_set):
                    unchanged.append(rel(path))
                    continue
                # v0.1.211: update all changed service blocks in a streamed
                # trailer. The old catalogSet-only path loaded the entire huge
                # JSON whenever a media/resolver setting changed.
                if _splice_catalog_headers_tail(path, {
                    "runtimeResolver": adv,
                    compat_key: compat,
                    "mediaService": media_adv,
                    "catalogSet": expected_set,
                }):
                    updated.append(rel(path))
                    if old_index_stamp:
                        storefront.note_header_only_index_change(path, old_index_stamp)
                    if old_download_stamp:
                        _note_header_only_catalog_change(path, old_download_stamp)
                    continue
            # Never materialise a giant legacy/unexpected JSON in RAM merely
            # to update a publication setting: that path caused OOM/HTTP 500.
            # A regeneration restores the canonical streamed header layout.
            if path.stat().st_size > 64 * 1024 * 1024:
                raise RuntimeError(
                    f"Entêtes de {path.name} impossibles à modifier en flux. "
                    "Regénère les exports unified puis réessaie la publication ; "
                    "aucune donnée existante n'a été écrasée."
                )
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                skipped.append(rel(path))
                continue
            if not isinstance(raw, dict):
                skipped.append(rel(path))
                continue
            changed = resolver_advertisement.apply_to_catalog_object(raw, resolver_settings)
            changed = media_cache.apply_to_catalog_object(raw) or changed
            changed = catalog_discovery.apply_to_catalog_object(raw, role=role) or changed
            if not changed:
                unchanged.append(rel(path))
                continue
            _atomic_write_text(path, _render_export(raw))
            updated.append(rel(path))
            if old_index_stamp:
                storefront.note_header_only_index_change(path, old_index_stamp)
            if old_download_stamp:
                _note_header_only_catalog_change(path, old_download_stamp)
    # 0.1.311: a header-only splice keeps every release row, so the link-quality
    # state of the export is unchanged. Without re-recording its new file stamp,
    # /download answered 503 « refresh required » for the public catalogues.
    public = [name for name in updated if name.startswith("exports/")]
    if public and links_before != "0" and link_health.revision() == links_before:
        try:
            for name in public:
                if name in exact_before:
                    link_health.restamp_export(links_before, name)
            rest = [name for name in public if name not in exact_before]
            if rest:
                link_health.mark_exports(links_before, rest)
        except Exception as exc:
            print(f"[GameSourceHub] ⚠️ exports: link quality stamp refresh failed after header splice: {type(exc).__name__}", flush=True)
    return {"updated": updated, "skipped": skipped, "unchanged": unchanged}


def _write_json_unconditional(path: Path, obj: Any) -> None:
    """Atomic JSON write without reparsing the existing large export.

    Used by post-restore rehydration: the durable unified catalog was just restored,
    so spending another full json.loads() only to decide whether a derivative changed
    is wasted work.
    """
    _atomic_write_text(path, json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")


def _rehydrate_unified_derivatives_from_durable_unlocked() -> dict[str, Any]:
    """Recreate compact/Hydra unified exports locally, with zero provider traffic.

    Results restore already contains ``data/unified/catalog.json``. Re-running the full
    identity pipeline synchronously used to turn a 30 MiB restore into a 30+ minute
    operation. This helper trusts that restored durable catalog as the immediate source
    of truth and only regenerates derivative files in a background worker.
    """
    if not DURABLE_UNIFIED.exists():
        return {"ok": False, "reason": "durable_unified_missing", "items": 0}
    raw = json.loads(DURABLE_UNIFIED.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        with _unified_generation_lock:
            changed_advertisement = apply_runtime_resolver_advertisement(raw)
            changed_media = apply_media_service_advertisement(raw)
            changed_discovery = apply_catalog_discovery(raw, role="catalog")
            if changed_advertisement or changed_media or changed_discovery:
                _write_json_unconditional(DURABLE_UNIFIED, raw)
                _write_json_unconditional(EXPORTS / "unified" / "catalog.json", raw)
    if not isinstance(raw, dict) or raw.get("schema") != "gamesourcehub-manifest-v1":
        raise ValueError("Catalogue durable unified invalide")
    rows = raw.get("items") or []
    if not isinstance(rows, list):
        raise ValueError("Catalogue durable unified sans liste items")
    try:
        register_media_catalog_items(rows)
    except Exception:
        pass
    items: list[CatalogItem] = []
    invalid = 0
    for entry in rows:
        if not isinstance(entry, dict):
            invalid += 1
            continue
        try:
            items.append(item_from_manifest_dict(entry))
        except Exception:
            invalid += 1
    generated_at = str(raw.get("generatedAt") or utc_now())
    index_catalog = {
        "schema": "gamesourcehub-index-v1",
        "generatedAt": generated_at,
        "sourceStats": raw.get("sourceStats") or {},
        "identityScan": raw.get("identityScan") or {},
        "identityBinding": raw.get("identityBinding") or {},
        "dedupe": raw.get("dedupe") or {},
        "items": [_catalog_index_item(x) for x in items],
        "games": _catalog_index_games(items),
    }
    apply_runtime_resolver_advertisement(index_catalog)
    apply_media_service_advertisement(index_catalog)
    apply_catalog_discovery(index_catalog, role="index")
    hydra = {"name": "GameSourceHub - All Sources", "downloads": [x.hydra_dict(False) for x in items]}
    hydra_enriched = {"name": "GameSourceHub - All Sources (enriched)", "downloads": [x.hydra_dict(True) for x in items]}
    # Serialize local derivatives together so a state-import invalidation cannot interleave
    # halfway through these three files. No network work happens while this lock is held.
    with _unified_generation_lock:
        _write_json_unconditional(EXPORTS / "unified" / "catalog.index.json", index_catalog)
        _write_json_unconditional(EXPORTS / "unified" / "hydra.json", hydra)
        _write_json_unconditional(EXPORTS / "unified" / "hydra-enriched.json", hydra_enriched)
    return {
        "ok": True,
        "items": len(items),
        "invalid_items": invalid,
        "catalog_index": str((EXPORTS / "unified" / "catalog.index.json").relative_to(ROOT)),
        "hydra": str((EXPORTS / "unified" / "hydra.json").relative_to(ROOT)),
        "hydra_enriched": str((EXPORTS / "unified" / "hydra-enriched.json").relative_to(ROOT)),
    }


def rehydrate_unified_derivatives_from_durable() -> dict[str, Any]:
    """Serialize restore rehydration with normal unified rebuilds.

    v0.1.164 only locked the individual final writes. A source job could finish a newer
    unified build between the durable read and those writes, after which the restore
    worker would overwrite its index/Hydra derivatives with stale rows. The restore
    job already runs in background, so waiting for the unified serializer is safe and
    preserves a single coherent generation across all four exports.
    """
    with _unified_lock:
        return _rehydrate_unified_derivatives_from_durable_unlocked()


def _catalog_item_count(path: Path) -> int | None:
    """Validate one row at a time; unchanged files reuse a small durable count."""
    from app.services.catalog_integrity import count
    return count(path, cache_root=ROOT / 'data' / 'catalog-integrity')


def _collect_durable_manifest_state() -> tuple[list[CatalogItem], dict[str, Any], dict[str, Any], int]:
    """Load the safest per-source snapshots without any provider/network work."""
    slugs: set[str] = set()
    for directory in (EXPORTS / "manifest", STATE_MANIFESTS, COMPLETE_MANIFESTS):
        if not directory.exists():
            continue
        slugs.update(p.stem for p in directory.glob("*.json") if p.is_file())

    raw_items: list[CatalogItem] = []
    source_stats: dict[str, Any] = {}
    source_state: dict[str, Any] = {}
    usable_manifests = 0
    for slug in sorted(slugs):
        chosen_items, raw = _read_old(slug)
        if raw is None:
            continue
        usable_manifests += 1
        clean = dict(raw)
        clean.pop("_snapshot_provenance", None)
        scan = clean.get("scan") or {}
        stats = dict(clean.get("stats") or {})
        stats.update({
            "scan_mode": scan.get("mode"),
            "baseline_complete": scan.get("baseline_complete") is True,
            "fresh_scanned": scan.get("fresh_scanned", stats.get("fresh_scanned")),
            "published_items": scan.get("published_items", stats.get("items")),
        })
        if scan.get("baseline_provenance"):
            stats["baseline_provenance"] = scan.get("baseline_provenance")
        key = str(clean.get("source") or slug)
        source_stats[key] = stats
        source_state[key] = {
            "mode": scan.get("mode"),
            "baseline_complete": scan.get("baseline_complete") is True,
            "fresh_scanned": scan.get("fresh_scanned"),
            "published_items": scan.get("published_items"),
            "generated_at": clean.get("generatedAt"),
        }
        try:
            source_state[key].update(source_runtime.public_state(key))
        except Exception:
            pass
        raw_items.extend(chosen_items)

    for key in source_runtime.list_slugs():
        row = source_state.setdefault(key, {})
        if isinstance(row, dict):
            row.update(source_runtime.public_state(key))
    return raw_items, source_stats, source_state, usable_manifests


def recover_empty_unified_from_manifests() -> dict[str, Any]:
    """Repair a zero/invalid unified catalog from durable source snapshots, locally.

    This is intentionally provider-free and exists as a disaster-recovery path. A
    source archive must never contain runtime ``data/`` or ``exports/`` files, but if a
    deployment ever replaces the unified catalog with an empty/test artifact we can
    rebuild the user's library immediately from ``data/source-manifests*`` and the
    persisted identity-binding database. A normal identity reindex is then queued by
    startup to refresh provider metadata/artwork in the background.
    """
    export_count = _catalog_item_count(EXPORTS / "unified" / "catalog.json")
    durable_count = _catalog_item_count(DURABLE_UNIFIED)

    if (durable_count or 0) > 0 and (export_count or 0) <= 0:
        raw = json.loads(DURABLE_UNIFIED.read_text(encoding="utf-8"))
        _write_json_unconditional(EXPORTS / "unified" / "catalog.json", raw)
        derived = rehydrate_unified_derivatives_from_durable()
        return {
            "recovered": True, "mode": "durable_unified_copy",
            "items": int(durable_count or 0), "derived": derived,
        }
    if (export_count or 0) > 0 and (durable_count or 0) <= 0:
        raw = json.loads((EXPORTS / "unified" / "catalog.json").read_text(encoding="utf-8"))
        _write_json_unconditional(DURABLE_UNIFIED, raw)
        derived = rehydrate_unified_derivatives_from_durable()
        return {
            "recovered": True, "mode": "export_unified_copy",
            "items": int(export_count or 0), "derived": derived,
        }

    if (export_count or 0) > 0 or (durable_count or 0) > 0:
        return {"recovered": False, "reason": "catalog_non_empty", "items": max(export_count or 0, durable_count or 0)}

    raw_items, source_stats, source_state, manifest_count = _collect_durable_manifest_state()
    if not raw_items:
        return {
            "recovered": False,
            "reason": "no_durable_manifest_items",
            "items": 0,
            "manifests": manifest_count,
        }

    for item in raw_items:
        source_id, source_name = canonical_source_identity(item.source)
        if source_name != item.source:
            item.extra = dict(item.extra or {})
            item.extra.setdefault("source_original", item.source)
            item.source = source_name
        item.extra = dict(item.extra or {})
        item.extra.setdefault("source_id", source_id)

    identity_conflicts_removed = sanitize_steam_identity_conflicts(raw_items)
    identity_bind = apply_identity_bindings(raw_items)
    identity_reconcile = reconcile_identity_siblings(raw_items)
    if identity_reconcile.get("propagated_groups") or identity_reconcile.get("completed_groups"):
        identity_bind = apply_identity_bindings(raw_items)
    identity_lookup_families = reconcile_exact_lookup_families(raw_items)
    identity_parent_content = reconcile_safe_parent_content(raw_items)
    identity_full_bundle_parent = reconcile_full_game_bundle_parent_content(raw_items)
    identity_mod_parent = reconcile_mod_parent_content(raw_items)
    reconcile_auxiliary_parent_content(raw_items)
    identity_local_closure = reconcile_local_identity_closure(raw_items, max_rounds=4)
    reconcile_gog_product_ownership(raw_items)
    identity_residual_classification = classify_unresolved_identity_content(raw_items)

    merged_items, dedupe = merge_duplicate_items(raw_items)
    classify_unresolved_identity_content(merged_items)
    reapply_dlc_named_full_bundles(merged_items)
    reapply_shared_igdb_detachments(merged_items)
    try:
        # No provider lookup on this recovery path: the marks of the last pass stand.
        settle_stated_year_marks(merged_items, None)
    except Exception:
        pass
    _unify_same_igdb_titles(merged_items)
    _assign_editions_by_release_year(merged_items)
    _annotate_display_titles(merged_items)
    catalog_items = [public_catalog_item(x.manifest_dict()) for x in merged_items]
    hydra_downloads = [x.hydra_dict(False) for x in merged_items]
    hydra_enriched = [x.hydra_dict(True) for x in merged_items]

    try:
        from app.services.identity import _LOOKUP_NORMALIZER_VERSION
        normalizer_version = int(_LOOKUP_NORMALIZER_VERSION)
    except Exception:
        normalizer_version = 0
    title_groups = {normalized_title(x.title) for x in raw_items if normalized_title(x.title)}
    unresolved_groups_all = {
        normalized_title(x.title) for x in raw_items
        if normalized_title(x.title) and not (x.steam_appid or (x.external_ids or {}).get("igdb_id"))
    }
    unresolved_groups = {
        normalized_title(x.title) for x in raw_items
        if normalized_title(x.title)
        and not (x.steam_appid or (x.external_ids or {}).get("igdb_id"))
        and not has_trusted_external_identity(x.external_ids or {})
        and str((x.extra or {}).get("identity_class") or "") not in {"composite", "auxiliary", "mod"}
    }
    identity_scan = {
        "enabled": False,
        "normalizer_version": normalizer_version,
        "recovery_only": True,
        "recovery_reason": "empty_unified_with_durable_manifests",
        "provider_calls": 0,
        "exact_lookup_family_reconcile": identity_lookup_families,
        "safe_parent_content_reconcile": identity_parent_content,
        "full_game_bundle_parent_reconcile": identity_full_bundle_parent,
        "mod_parent_content_reconcile": identity_mod_parent,
        "local_fixed_point_closure": identity_local_closure,
        "residual_classification": identity_residual_classification,
        "groups": len(title_groups),
        "unresolved_all": len(unresolved_groups_all),
        "unresolved": len(unresolved_groups),
        "final_reconcile": identity_reconcile,
        "exact_lookup_family_reconcile": identity_lookup_families,
    }

    unified_catalog = {
        "schema": "gamesourcehub-manifest-v1",
        "generatedAt": utc_now(),
        "sourceStats": source_stats,
        "sourceState": source_state,
        "identityConflictsRemoved": identity_conflicts_removed,
        "identityScan": identity_scan,
        "identityBinding": identity_bind,
        "identityMetadata": {"recovery_only": True, "provider_calls": 0},
        "dedupe": dedupe,
        "recovery": {
            "mode": "durable_source_manifests",
            "manifests": manifest_count,
            "raw_items": len(raw_items),
            "published_items": len(catalog_items),
        },
        "items": catalog_items,
    }
    apply_runtime_resolver_advertisement(unified_catalog)
    apply_media_service_advertisement(unified_catalog)
    apply_catalog_discovery(unified_catalog, role="catalog")
    index_catalog = {
        "schema": "gamesourcehub-index-v1",
        "generatedAt": unified_catalog["generatedAt"],
        "sourceStats": source_stats,
        "identityScan": identity_scan,
        "identityBinding": identity_bind,
        "identityMetadata": unified_catalog["identityMetadata"],
        "dedupe": dedupe,
        "items": [_catalog_index_item(x) for x in merged_items],
        "games": _catalog_index_games(merged_items),
    }
    apply_runtime_resolver_advertisement(index_catalog)
    apply_media_service_advertisement(index_catalog)
    apply_catalog_discovery(index_catalog, role="index")

    with _unified_generation_lock:
        _write_json_unconditional(EXPORTS / "unified" / "catalog.json", public_catalog_document(unified_catalog))
        _write_json_unconditional(DURABLE_UNIFIED, unified_catalog)
        _write_json_unconditional(EXPORTS / "unified" / "catalog.index.json", index_catalog)
        _write_json_unconditional(EXPORTS / "unified" / "hydra.json", {
            "name": "GameSourceHub - All Sources", "downloads": hydra_downloads,
        })
        _write_json_unconditional(EXPORTS / "unified" / "hydra-enriched.json", {
            "name": "GameSourceHub - All Sources (enriched)", "downloads": hydra_enriched,
        })

    return {
        "recovered": True,
        "mode": "durable_source_manifests",
        "items": len(catalog_items),
        "raw_items": len(raw_items),
        "manifests": manifest_count,
        "identity_binding": identity_bind,
        "identity_reconcile": identity_reconcile,
    }


_TOP_LEVEL_ITEMS_MARKER = b'\n  "items": '
_SOURCE_STATE_HEAD_LIMIT = 32 * 1024 * 1024
_STREAM_CHUNK = 1024 * 1024


def _read_catalog_head(path: Path) -> bytes | None:
    """Read only the structured-catalogue header that precedes the large ``items`` list.

    The unified catalogue keeps all runtime/identity summaries before ``items``.  Keeping
    this read bounded avoids allocating the complete 100-400 MiB catalogue merely to
    update ``sourceState``.  Unexpected layouts deliberately fall back to the legacy
    full JSON path.
    """
    try:
        buf = bytearray()
        with path.open("rb") as fh:
            search_from = 0
            while len(buf) <= _SOURCE_STATE_HEAD_LIMIT:
                chunk = fh.read(min(_STREAM_CHUNK, _SOURCE_STATE_HEAD_LIMIT + 1 - len(buf)))
                if not chunk:
                    return None
                previous = len(buf)
                buf.extend(chunk)
                # Search only the newly appended window plus the marker overlap; this
                # keeps an unusually large (but still bounded) header linear-time.
                search_from = max(search_from, previous - len(_TOP_LEVEL_ITEMS_MARKER) + 1)
                stop = buf.find(_TOP_LEVEL_ITEMS_MARKER, search_from)
                if stop >= 0:
                    return bytes(buf[:stop])
                search_from = max(0, len(buf) - len(_TOP_LEVEL_ITEMS_MARKER) + 1)
    except OSError:
        return None
    return None


def _file_parts(path: Path, *, offset: int = 0):
    """Yield a file as bounded chunks; safe as input to ``_atomic_write_parts``."""
    with path.open("rb") as fh:
        if offset:
            fh.seek(offset)
        while True:
            chunk = fh.read(_STREAM_CHUNK)
            if not chunk:
                break
            yield chunk


def _files_equal(left: Path, right: Path) -> bool:
    """Byte-compare two potentially large files without loading either into memory."""
    try:
        if left.stat().st_size != right.stat().st_size:
            return False
        with left.open("rb") as a, right.open("rb") as b:
            while True:
                ca = a.read(_STREAM_CHUNK)
                cb = b.read(_STREAM_CHUNK)
                if ca != cb:
                    return False
                if not ca:
                    return True
    except OSError:
        return False


def _merge_source_state(state: Any, stats: Any, slug: str | None) -> tuple[dict[str, Any], int]:
    state = dict(state) if isinstance(state, dict) else {}
    slugs = [slug] if slug else sorted(set(state) | set((stats or {}).keys() if isinstance(stats, dict) else ()))
    touched = 0
    for key in slugs:
        if not key:
            continue
        runtime = source_runtime.public_state(str(key))
        if not runtime:
            continue
        row = state.get(str(key))
        row = dict(row) if isinstance(row, dict) else {}
        row.update(runtime)
        state[str(key)] = row
        touched += 1
    return state, touched


def _source_state_head(path: Path) -> tuple[bytes, str, Any, int, int, Any] | None:
    """Bounded header of a unified catalogue and the position of its ``sourceState``.

    Returns ``(head_bytes, head, state, start, end, stats)`` or None when the file does not
    use the streamed layout (``sourceState`` before ``items``)."""
    head_bytes = _read_catalog_head(path)
    if head_bytes is None or not head_bytes.startswith(b'{\n  "'):
        return None
    try:
        head = head_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if '"schema": "gamesourcehub-manifest-v1"' not in head[:512]:
        return None
    decoder = json.JSONDecoder()

    def top_level(key: str) -> tuple[Any, int, int] | None:
        marker = "\n  " + json.dumps(key) + ": "
        idx = head.find(marker)
        if idx < 0:
            return None
        start = idx + len(marker)
        try:
            value, end = decoder.raw_decode(head, start)
        except ValueError:
            return None
        return value, start, end

    found = top_level("sourceState")
    if found is None:
        return None
    stats = top_level("sourceStats")
    return head_bytes, head, found[0], found[1], found[2], stats[0] if stats else {}


def _write_source_state(path: Path, parsed, new_state: dict[str, Any]) -> None:
    """Replace the ``sourceState`` value in place; every other byte is copied unchanged."""
    head_bytes, head, _old, start, end, _stats = parsed
    prefix = "{\n  " + json.dumps("sourceState") + ": "
    rendered = json.dumps({"sourceState": new_state}, indent=2, ensure_ascii=False)
    body = rendered[len(prefix):-2].encode("utf-8")
    start_b = len(head[:start].encode("utf-8"))
    end_b = len(head[:end].encode("utf-8"))

    def spliced_parts():
        yield head_bytes[:start_b]
        yield body
        yield from _file_parts(path, offset=end_b)

    _atomic_write_parts(path, spliced_parts())


def _splice_source_state(slug: str | None) -> dict[str, Any] | None:
    """Rewrite ``sourceState`` without parsing or buffering the release payload.

    v0.1.167 keeps the v0.1.166 semantic splice but reads only the bounded header
    before ``items``.  The untouched release tail is copied in chunks to the atomic
    temp file.

    0.1.445: the public export gets the same header splice instead of a copy of the
    durable catalogue. The durable copy keeps every link while the export leaves out the
    excluded ones, so the copy put excluded links back in the export and Publication then
    rebuilt the whole catalogue (an hour or more) after every PC scan. The two files were
    also byte-compared twice (about 4.5 GB read per job). A header-only splice keeps
    every release row of the export, so its link state stays what it was.
    """
    parsed = _source_state_head(DURABLE_UNIFIED)
    if parsed is None:
        return None
    old_state = parsed[2]
    new_state, touched = _merge_source_state(old_state, parsed[5], slug)
    if not touched:
        return {"updated": False, "reason": "runtime_missing"}

    export_path = EXPORTS / "unified" / "catalog.json"
    state_changed = new_state != old_state
    if state_changed:
        old_durable_stamp=store_downloads._stamp(DURABLE_UNIFIED)
        _write_source_state(DURABLE_UNIFIED, parsed, new_state)
        _note_header_only_catalog_change(DURABLE_UNIFIED,old_durable_stamp)
    parsed = None

    # Re-apply the latest service headers even on a no-op state refresh.  The check
    # reads only the tail in the common case.
    header_result = refresh_unified_catalog_headers(
        [(DURABLE_UNIFIED, "catalog")], root=ROOT,
    )
    header_changed = bool(header_result.get("updated"))

    export_head = _source_state_head(export_path) if export_path.is_file() else None
    export_state_changed = False
    export_header_changed = False
    if export_head is not None:
        if export_head[2] != new_state:
            from app.services import link_health
            links_before = link_health.revision()
            # Only an export whose rows were validated for this link revision stays so.
            was_current = links_before != '0' and link_health.exports_current(export_path)
            # 0.1.445 (link scopes): the rows are untouched, so an export current for the
            # exact link test keeps its scope and digest under the new file stamp.
            was_exact = was_current and link_health.exports_current(export_path, exact=True)
            old_export_stamp = store_downloads._stamp(export_path)
            _write_source_state(export_path, export_head, new_state)
            _note_header_only_catalog_change(export_path, old_export_stamp)
            export_state_changed = True
            if was_current and link_health.revision() == links_before:
                try:
                    if was_exact:
                        link_health.restamp_export(links_before, 'exports/unified/catalog.json')
                    else:
                        link_health.mark_exports(links_before, ['exports/unified/catalog.json'])
                except Exception as exc:
                    print(f"[GameSourceHub] ⚠️ exports: link quality stamp refresh failed after source-state splice: {type(exc).__name__}", flush=True)
        export_head = None
        export_header_changed = bool(refresh_unified_catalog_headers(
            [(export_path, "catalog")], root=ROOT,
        ).get("updated"))
        export_synced = True
    else:
        # Missing or legacy-layout export: copy the durable catalogue, as before 0.1.445.
        export_synced = _files_equal(DURABLE_UNIFIED, export_path)
    if not export_synced:
        from app.services import delivery_recovery, link_health
        links_before = link_health.revision()
        unfiltered = links_before != '0' and delivery_recovery._unrestricted()
        _atomic_write_parts(export_path, _file_parts(DURABLE_UNIFIED))
        # 0.1.352: with no link excluded, the durable bytes are exactly the filtered export,
        # so its link-quality stamp is re-recorded. Without it, a startup source-state refresh
        # (after an interrupted job) left /download and the link automation blocked on
        # « exports not current ». With exclusions, the stamp stays stale and Publication
        # rebuilds a filtered export, as before.
        if unfiltered and link_health.revision() == links_before and delivery_recovery._unrestricted():
            try:
                link_health.mark_exports(links_before, ['exports/unified/catalog.json'])
            except Exception as exc:
                print(f"[GameSourceHub] ⚠️ exports: link quality stamp refresh failed after source-state copy: {type(exc).__name__}", flush=True)

    if not state_changed and not header_changed and export_synced and not export_state_changed and not export_header_changed:
        return {"updated": True, "sources": touched, "unchanged": True, "mode": "splice"}
    result = {"updated": True, "sources": touched, "mode": "splice"}
    if not state_changed and not header_changed and (not export_synced or export_state_changed or export_header_changed):
        result["export_resynced"] = True
    if header_changed or export_header_changed:
        result["headers_refreshed"] = True
    return result


def refresh_unified_source_state(slug: str | None = None) -> dict[str, Any]:
    """Refresh only runtime source state without touching catalog items/releases.

    Failed attempts must be visible to consumers even though the durable manifest is
    intentionally left untouched. This small rewrite updates ``sourceState`` in the
    unified catalog while preserving every release and sourceStats byte-for-byte at
    the semantic level.
    """
    with _unified_lock:
        with _unified_generation_lock:
            spliced = _splice_source_state(slug)
        if spliced is not None:
            return spliced
        candidates = (DURABLE_UNIFIED, EXPORTS / "unified" / "catalog.json")
        raw = None
        for path in candidates:
            if not path.exists():
                continue
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(value, dict) and value.get("schema") == "gamesourcehub-manifest-v1":
                raw = value
                break
        if raw is None:
            return {"updated": False, "reason": "unified_missing"}

        state = raw.setdefault("sourceState", {})
        if not isinstance(state, dict):
            state = {}
            raw["sourceState"] = state
        slugs = [slug] if slug else sorted(set(state) | set((raw.get("sourceStats") or {}).keys()))
        touched = 0
        for key in slugs:
            if not key:
                continue
            runtime = source_runtime.public_state(str(key))
            if not runtime:
                continue
            row = state.setdefault(str(key), {})
            if not isinstance(row, dict):
                row = {}
                state[str(key)] = row
            row.update(runtime)
            touched += 1
        if not touched:
            return {"updated": False, "reason": "runtime_missing"}
        # The source-state rewrite is another full catalog write. Re-apply the latest
        # service headers while holding the same final-write lock as Publication so it
        # cannot resurrect a resolver URL that the user just changed.
        with _unified_generation_lock:
            apply_runtime_resolver_advertisement(raw)
            apply_media_service_advertisement(raw)
            apply_catalog_discovery(raw, role="catalog")
            export_path = EXPORTS / "unified" / "catalog.json"
            old_stamp = store_downloads._stamp(export_path) if export_path.is_file() and _files_equal(DURABLE_UNIFIED,export_path) else ''
            old_durable_stamp=store_downloads._stamp(DURABLE_UNIFIED)
            _dump(DURABLE_UNIFIED, raw)
            _note_header_only_catalog_change(DURABLE_UNIFIED,old_durable_stamp)
            _dump(export_path, raw)
            if old_stamp:
                _note_header_only_catalog_change(export_path,old_stamp)
        return {"updated": True, "sources": touched}

def _apply_catalog_admin_overrides(result: Any) -> Any:
    """Re-apply persistent catalog-admin artwork overrides under the final-write lock."""
    try:
        from app.services.catalog_admin import apply_overrides_to_exports, finalize_build_overrides
        # RLock: build_unified may already hold this during its final stage, while
        # direct/internal callers still get the same serialization guarantee.
        with _unified_generation_lock:
            if isinstance(result, dict) and isinstance(result.get("catalog_admin_applied"), dict):
                # v0.1.186: the build wrote the overrides itself; no re-parse needed.
                return finalize_build_overrides(result)
            return apply_overrides_to_exports(result)
    except Exception as exc:
        if isinstance(result, dict):
            result = dict(result)
            result["catalog_admin"] = {"error": f"{type(exc).__name__}: {exc}"}
        return result
