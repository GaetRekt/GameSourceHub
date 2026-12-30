from __future__ import annotations

import codecs
import heapq
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.paths import state_root
from app.catalog import hydra_downloaders_for_uri, hydra_export_url, hydra_multipart_hoster_for_uri, canonical_source_identity

ROOT = state_root()
EXPORT_CATALOG = ROOT / "exports" / "unified" / "catalog.json"
DURABLE_CATALOG = ROOT / "data" / "unified" / "catalog.json"
_SCHEMA = "gamesourcehub-catalog-audit-sample-v1"
_ITEMS_MARKER = b'\n  "items": '
_CHUNK = 1024 * 1024
_HEAD_LIMIT = 32 * 1024 * 1024
_MAX_ITEM_BUFFER = 32 * 1024 * 1024

_SECRET_KEYS = {
    "authorization", "proxy_authorization", "cookie", "cookies", "set_cookie",
    "token", "access_token", "refresh_token", "api_key", "apikey", "secret",
    "client_secret", "password", "archive_password", "passkey", "session_token",
    "private_key", "auth_key", "sessionid",
}
_SECRET_QUERY_KEYS = {
    "token", "access_token", "auth", "authorization", "signature", "sig",
    "expires", "x-amz-signature", "x-amz-credential", "x-amz-security-token",
    "key", "apikey", "api_key", "passkey", "authkey",
    "session", "sessionid", "sid", "download_key", "userkey",
}


def _catalog_path() -> Path:
    if EXPORT_CATALOG.is_file():
        return EXPORT_CATALOG
    if DURABLE_CATALOG.is_file():
        return DURABLE_CATALOG
    return EXPORT_CATALOG


def _find_items_array(path: Path, *, array_key: str = 'items') -> tuple[int, dict[str, Any]]:
    """Return byte offset immediately after the top-level ``items`` opening bracket.

    GameSourceHub writes the unified catalogue with two-space indentation.  We scan only
    the bounded header, parse it separately for audit metadata, and leave the potentially
    hundreds-of-megabytes release array on disk.
    """
    marker = ('\n  "' + array_key + '": ').encode()
    buf = bytearray()
    search_from = 0
    with path.open("rb") as fh:
        while len(buf) <= _HEAD_LIMIT:
            chunk = fh.read(min(_CHUNK, _HEAD_LIMIT + 1 - len(buf)))
            if not chunk:
                break
            previous = len(buf)
            buf.extend(chunk)
            search_from = max(search_from, previous - len(marker) + 1)
            idx = buf.find(marker, search_from)
            if idx >= 0:
                value_start = idx + len(marker)
                pos = value_start
                while pos < len(buf) and chr(buf[pos]).isspace():
                    pos += 1
                if pos >= len(buf) or buf[pos] != ord("["):
                    raise ValueError("tableau items introuvable dans catalog.json")
                # The prefix ends with the comma that precedes the top-level items key.
                # Remove it and close the object so the small catalogue header becomes
                # valid JSON on its own.
                raw_head = bytes(buf[:idx]).rstrip()
                if raw_head.endswith(b","):
                    raw_head = raw_head[:-1]
                try:
                    header = json.loads(raw_head + b"\n}")
                except Exception:
                    header = {}
                return pos + 1, header if isinstance(header, dict) else {}
            search_from = max(0, len(buf) - len(marker) + 1)
    raise ValueError("format catalog.json non reconnu (items absent du header)")


def _find_top_level_array(path: Path, array_key: str) -> int:
    """Byte offset after the ``[`` of a top-level array anywhere in the file (0.1.379).

    ``catalog.index.json`` keeps a ~190 MB ``items`` array before ``games``, beyond the
    32 MiB header window of ``_find_items_array``. Two-space indentation is reserved for
    top-level keys in the GameSourceHub writer, so the marker cannot match a nested key.
    Chunks are scanned with an overlap and dropped: memory stays bounded."""
    marker = ('\n  "' + array_key + '": ').encode()
    keep = len(marker) + 64
    base = 0
    tail = b""
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            buf = tail + chunk
            idx = buf.find(marker)
            if idx >= 0:
                pos = idx + len(marker)
                rest = buf[pos:pos + 64] + fh.read(64)
                skip = len(rest) - len(rest.lstrip())
                if not rest[skip:skip + 1] == b"[":
                    raise ValueError("tableau " + array_key + " introuvable")
                return base - len(tail) + pos + skip + 1
            tail = buf[-keep:]
            base += len(chunk)
    raise ValueError("tableau " + array_key + " absent")


def iter_top_level_array(path: Path, array_key: str) -> Iterator[dict[str, Any]]:
    """Stream the objects of one top-level array, wherever it sits in the file."""
    return _iter_array(path, _find_top_level_array(path, array_key), validate_tail=False)


def iter_catalog_items(path: Path, *, validate_tail: bool = False, array_key: str = 'items') -> tuple[dict[str, Any], Iterator[dict[str, Any]]]:
    """Stream top-level catalogue items without materialising the full JSON document."""
    offset, header = _find_items_array(path, array_key=array_key)
    return header, _iter_array(path, offset, validate_tail=validate_tail)


def _iter_array(path: Path, offset: int, *, validate_tail: bool = False) -> Iterator[dict[str, Any]]:
    def _iter() -> Iterator[dict[str, Any]]:
        decoder = json.JSONDecoder()
        utf8 = codecs.getincrementaldecoder("utf-8")()
        buffer = ""
        pos = 0
        eof = False
        with path.open("rb") as fh:
            fh.seek(offset)
            while True:
                while True:
                    while pos < len(buffer) and (buffer[pos].isspace() or buffer[pos] == ","):
                        pos += 1
                    if pos < len(buffer):
                        if buffer[pos] == "]":
                            if validate_tail:
                                tail=buffer[pos+1:] + utf8.decode(fh.read(_HEAD_LIMIT+1), final=True)
                                if len(tail.encode('utf-8'))>_HEAD_LIMIT or fh.read(1):
                                    raise ValueError('catalog.json trailer too large')
                                json.loads('{"items":[]'+tail)
                            return
                        break
                    if eof:
                        raise ValueError("catalog.json tronqué dans items")
                    chunk = fh.read(_CHUNK)
                    if chunk:
                        buffer = buffer[pos:] + utf8.decode(chunk, final=False)
                        pos = 0
                    else:
                        buffer = buffer[pos:] + utf8.decode(b"", final=True)
                        pos = 0
                        eof = True
                while True:
                    try:
                        value, end = decoder.raw_decode(buffer, pos)
                        pos = end
                        if isinstance(value, dict):
                            yield value
                        break
                    except json.JSONDecodeError as exc:
                        if eof:
                            raise ValueError(f"catalog.json invalide dans items: {exc}") from exc
                        # Preserve only the unconsumed object. An individual catalogue
                        # row should stay tiny compared with the complete file; cap the
                        # buffer to fail safely on corrupt input instead of re-growing to
                        # hundreds of MiB.
                        buffer = buffer[pos:]
                        pos = 0
                        if len(buffer.encode("utf-8", "ignore")) > _MAX_ITEM_BUFFER:
                            raise ValueError("entrée catalog.json anormalement volumineuse")
                        chunk = fh.read(_CHUNK)
                        if chunk:
                            buffer += utf8.decode(chunk, final=False)
                        else:
                            buffer += utf8.decode(b"", final=True)
                            eof = True
                if pos > _CHUNK:
                    buffer = buffer[pos:]
                    pos = 0

    return _iter()


def _parse_time(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        normalized = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        # Accept a year/date prefix without treating arbitrary version numbers as time.
        match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
        if not match:
            return None
        try:
            return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)), tzinfo=timezone.utc).timestamp()
        except Exception:
            return None


def _latest_date(item: dict[str, Any]) -> tuple[float | None, str | None, str | None]:
    # Mirrors the user-visible Hydra freshness semantics first, then falls back to the
    # source-discovery/release dates. ``scraped_at`` is deliberately excluded: a new
    # scan must not make every old game look recent.
    for key in ("updated_at", "published_at", "source_added_at", "release_date", "hydra_date"):
        value = item.get(key)
        parsed = _parse_time(value)
        if parsed is not None:
            return parsed, key, str(value)
    return None, None, None


def _redact_url(value: str) -> tuple[str, int]:
    text = str(value or "")
    if not text:
        return text, 0
    if text.startswith("magnet:"):
        # An audit archive can be shared with support. Tracker URLs and web
        # seeds occasionally embed a private passkey in a *path*, not a named
        # query parameter. Keep the infohash for debugging but omit those URLs.
        try:
            parts = urlsplit(text)
            query = []
            changed = 0
            for key, val in parse_qsl(parts.query, keep_blank_values=True):
                if key.casefold() in {"tr", "ws", "as", "xs", "mt", "kt"} | _SECRET_QUERY_KEYS:
                    query.append((key, "[REDACTED]"))
                    changed += 1
                else:
                    query.append((key, val))
            return (urlunsplit((parts.scheme, parts.netloc, parts.path,
                               urlencode(query, doseq=True), parts.fragment)), changed) if changed else (text, 0)
        except ValueError:
            return "magnet:[REDACTED]", 1
    try:
        parts = urlsplit(text)
    except Exception:
        return text, 0
    if not parts.scheme or not parts.netloc or not parts.query:
        return text, 0
    changed = 0
    query: list[tuple[str, str]] = []
    for key, val in parse_qsl(parts.query, keep_blank_values=True):
        if key.casefold() in _SECRET_QUERY_KEYS:
            query.append((key, "[REDACTED]"))
            changed += 1
        else:
            query.append((key, val))
    if not changed:
        return text, 0
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), parts.fragment)), changed


def _safe_copy(value: Any, *, key: str = "") -> tuple[Any, int]:
    if key.casefold() in _SECRET_KEYS:
        return "[REDACTED]", 1
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        redactions = 0
        for k, v in value.items():
            clean, count = _safe_copy(v, key=str(k))
            out[str(k)] = clean
            redactions += count
        return out, redactions
    if isinstance(value, list):
        out = []
        redactions = 0
        for row in value:
            clean, count = _safe_copy(row)
            out.append(clean)
            redactions += count
        return out, redactions
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return _redact_url(value)
    return value, 0


def _sample_source_quality(source: str, rows: list[dict[str, Any]], total: int, *, now_ts: float) -> tuple[dict[str, Any], list[dict[str, str]]]:
    readiness: dict[str, int] = {}
    uri_count = 0
    max_uri_count = 0
    dated: list[tuple[float, str | None, str | None]] = []
    date_kinds: dict[str, int] = {}
    hydra_feed_urls: list[str] = []
    suspicious_packages: list[str] = []
    invalid_standalone_requirements: list[str] = []
    canonical_versions: dict[tuple[str, str], list[str]] = {}
    download_option_count = 0
    multipart_option_count = 0
    partial_multipart_options: list[str] = []
    mirror_group_count = 0
    max_mirrors_per_group = 0
    download_methods: dict[str, int] = {}
    hydra_compatible_uri_count = 0
    hydra_unsupported_uri_count = 0
    hydra_downloaders: dict[str, int] = {}
    hydra_multipart_hoster_uris = 0
    conflicting_modes: list[str] = []
    noisy_genres: dict[str, int] = {}
    partial_multipart_option_count = 0
    incomplete_only_items: list[str] = []
    # Only structural/advertising terms: never reject unknown legitimate genres
    # merely because they do not appear in a fixed IGDB dictionary.
    ignored_genres = {"officialservers", "unofficialservers", "full version pre-installed game",
                      "3d", "2d", "controller", "first-person", "third-person"}

    for row in rows:
        summary = row.get("download_summary") if isinstance(row.get("download_summary"), dict) else {}
        best = str(summary.get("best") or "unknown")
        readiness[best] = readiness.get(best, 0) + 1
        uris = row.get("uris") if isinstance(row.get("uris"), list) else []
        uri_count += len(uris)
        max_uri_count = max(max_uri_count, len(uris))
        for uri in uris:
            url = str(uri.get("url") or "") if isinstance(uri, dict) else str(uri or "")
            if not url:
                continue
            # Judge the URL as GSH exports it to Hydra (canonical hoster spelling).
            url = hydra_export_url(url)
            downloaders = hydra_downloaders_for_uri(url)
            if downloaders:
                hydra_compatible_uri_count += 1
                for downloader in downloaders:
                    hydra_downloaders[downloader] = hydra_downloaders.get(downloader, 0) + 1
            else:
                hydra_unsupported_uri_count += 1
            if hydra_multipart_hoster_for_uri(url):
                hydra_multipart_hoster_uris += 1

        title_for_warnings = str(row.get("title") or "")
        cap = str(row.get("capability") or "").upper()
        modes = {str(mode).casefold() for mode in (row.get("game_modes") or []) if isinstance(mode, str)}
        details = row.get("multiplayer_details") if isinstance(row.get("multiplayer_details"), dict) else {}
        remote_play = bool(modes & {"multiplayer", "co-operative", "cooperative", "split screen"}) or any(
            details.get(key) is True for key in ("splitscreen", "onlinecoop", "offlinecoop", "lancoop")
        )
        if cap == "SOLO" and remote_play:
            conflicting_modes.append(title_for_warnings)
        for genre in row.get("genres") or []:
            if isinstance(genre, str) and genre.strip().casefold() in ignored_genres:
                noisy_genres[genre.strip()] = noisy_genres.get(genre.strip(), 0) + 1

        options_contract = row.get("download_options") if isinstance(row.get("download_options"), dict) else {}
        options = options_contract.get("options") if isinstance(options_contract.get("options"), list) else []
        download_option_count += len(options)
        multipart_option_count += sum(1 for option in options if isinstance(option, dict) and option.get("multipart"))
        mirror_group_count += int(options_contract.get("mirror_group_count") or 0)
        for option in options:
            if not isinstance(option, dict):
                continue
            method = str(option.get("method") or "unknown")
            download_methods[method] = download_methods.get(method, 0) + 1
            if option.get("multipart") and str(option.get("completeness") or "") == "partial":
                partial_multipart_options.append(title_for_warnings)
                partial_multipart_option_count += 1
            for group in option.get("groups") or []:
                if isinstance(group, dict):
                    max_mirrors_per_group = max(max_mirrors_per_group, len(group.get("uri_ids") or []))

        if options and all(isinstance(opt, dict) and opt.get("multipart")
                           and opt.get("completeness") == "partial" for opt in options):
            incomplete_only_items.append(title_for_warnings)

        date_value = row.get("_audit_sample_date")
        date_kind = str(row.get("_audit_sample_date_kind") or "") or None
        parsed = _parse_time(date_value)
        if parsed is not None:
            dated.append((parsed, date_kind, str(date_value)))
            if date_kind:
                date_kinds[date_kind] = date_kinds.get(date_kind, 0) + 1

        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        feed_url = str(extra.get("hydra_feed_url") or "").strip()
        if feed_url and feed_url not in hydra_feed_urls:
            hydra_feed_urls.append(feed_url)

        package = row.get("package_summary") if isinstance(row.get("package_summary"), dict) else {}
        title = str(row.get("title") or "")
        # Older Hydra snapshots can omit the word "repack" from the display title
        # even though the magnet filename still contains it (notably FitGirl).  Use
        # the same combined evidence as package migration and require additive
        # "+ Bonus..." wording before flagging a sidecar classification.
        package_text = " ".join(
            part for part in [
                title,
                str(extra.get("hydra_raw_title") or ""),
                *[str(uri.get("label") or "") for uri in uris if isinstance(uri, dict)],
                *[str(uri.get("filename") or "") for uri in uris if isinstance(uri, dict)],
            ] if part
        )
        hydra_feed_id = str(extra.get("hydra_feed_source_id") or "").casefold()
        repack_evidence = bool(re.search(r"\brepack\b", package_text, re.I)) or hydra_feed_id in {"dodi", "fitgirl"} or source.casefold() in {"dodi", "fitgirl"}
        additive_bonus = bool(re.search(r"\+\s*(?:bonus(?:\s+content|\s+soundtrack)?|soundtrack|ost|artbook|wallpapers?)\b", package_text, re.I))
        if repack_evidence and additive_bonus and package.get("primary_package_type") not in {None, "full_game"}:
            suspicious_packages.append(title)

        # A standalone full game must not carry a requires_version dependency.
        # This catches stale sidecar metadata such as a parsed download size being
        # left behind after a package is promoted to full_game.
        if any(
            isinstance(uri, dict)
            and str(uri.get("package_type") or "") == "full_game"
            and uri.get("requires_existing_game") is False
            and str(uri.get("install_mode") or "") == "standalone"
            and str(uri.get("requires_version") or "").strip()
            for uri in uris
        ):
            invalid_standalone_requirements.append(title)

        canonical = str(row.get("canonical_game_id") or "").strip()
        version = str(row.get("version") or "").strip()
        # A duplicate warning is actionable only when the version itself is known.
        # Same canonical game + blank version can legitimately represent unrelated
        # source revisions and must not be reported as a duplicate.
        if canonical and version:
            canonical_versions.setdefault((canonical, version), []).append(title)

    latest = max(dated, default=None, key=lambda x: x[0])
    oldest = min(dated, default=None, key=lambda x: x[0])
    freshness_days = None
    freshness_state = "unknown"
    if latest is not None:
        freshness_days = max(0, int((now_ts - latest[0]) // 86400))
        # release_date-only providers (notably BCU GoG) express game release time, not
        # feed freshness; expose the age but do not call the source stale from that alone.
        if set(date_kinds) == {"release_date"}:
            freshness_state = "release-date-only"
        elif freshness_days <= 14:
            freshness_state = "fresh"
        elif freshness_days <= 90:
            freshness_state = "aging"
        else:
            freshness_state = "stale"

    duplicate_same_version = [
        {"canonicalGameId": key[0], "version": key[1] or None, "titles": titles}
        for key, titles in canonical_versions.items() if len(titles) > 1
    ]
    warnings: list[dict[str, str]] = []
    if freshness_state == "stale":
        warnings.append({"source": source, "code": "stale_source_dates", "detail": f"latest source date is {freshness_days} day(s) old"})
    missing_sizes = sum(1 for row in rows if row.get("size_bytes") in (None, "") and not row.get("size_text"))
    if rows and missing_sizes == len(rows):
        warnings.append({"source": source, "code": "sample_missing_sizes", "detail": "all sampled rows are missing size metadata"})
    if rows and (max_uri_count >= 100 or (uri_count / max(1, len(rows))) >= 20):
        warnings.append({"source": source, "code": "high_uri_fanout", "detail": f"{uri_count} URI(s) across {len(rows)} sampled rows; max {max_uri_count} on one item"})
    if suspicious_packages:
        warnings.append({"source": source, "code": "repack_not_full_game", "detail": f"{len(suspicious_packages)} sampled repack(s) are not classified as full_game"})
    if invalid_standalone_requirements:
        warnings.append({"source": source, "code": "standalone_full_game_requires_version", "detail": f"{len(invalid_standalone_requirements)} standalone full-game row(s) still carry requires_version"})
    if duplicate_same_version:
        warnings.append({"source": source, "code": "same_version_duplicate_canonical", "detail": f"{len(duplicate_same_version)} canonical/version pair(s) appear more than once in the sample"})
    if partial_multipart_options:
        warnings.append({
            "source": source, "code": "partial_multipart_download",
            "detail": f"{partial_multipart_option_count} multipart option(s) have missing required part(s)",
        })
    if conflicting_modes:
        warnings.append({"source": source, "code": "capability_metadata_conflict",
                         "detail": f"{len(conflicting_modes)} sampled item(s) advertised SOLO but have multiplayer/split-screen metadata"})
    if noisy_genres:
        warnings.append({"source": source, "code": "genre_taxonomy_noise",
                         "detail": f"{sum(noisy_genres.values())} non-genre term(s) among sample genres"})
    if incomplete_only_items:
        warnings.append({"source": source, "code": "no_complete_multipart_alternative",
                         "detail": f"{len(incomplete_only_items)} sampled item(s) have only incomplete multipart alternatives"})
    if uri_count and hydra_compatible_uri_count == 0:
        warnings.append({
            "source": source, "code": "hydra_no_supported_transport",
            "detail": "none of the sampled transport URLs is directly supported by Hydra 4.3 downloaders",
        })

    quality = {
        "catalogItemsForSource": total,
        "sampled": len(rows),
        "withSteamAppId": sum(1 for row in rows if str((row.get("external_ids") or {}).get("steam_appid") or row.get("steam_appid") or "").strip()),
        "withIgdbId": sum(1 for row in rows if str((row.get("external_ids") or {}).get("igdb_id") or row.get("igdb_id") or "").strip()),
        "withSize": len(rows) - missing_sizes,
        "withSourceDate": len(dated),
        "withArtwork": sum(1 for row in rows if bool(row.get("artwork") or row.get("artworks") or row.get("screenshots"))),
        "hypervisorItems": sum(1 for row in rows if row.get("hypervisor_bypass") is True or str(row.get("release_variant") or "").casefold() == "hypervisor"),
        "hypervisorRequiredItems": sum(1 for row in rows if row.get("hypervisor_required") is True),
        "uriCount": uri_count,
        "avgUriCountPerItem": round(uri_count / max(1, len(rows)), 2),
        "maxUriCountPerItem": max_uri_count,
        "downloadOptionCount": download_option_count,
        "avgDownloadOptionsPerItem": round(download_option_count / max(1, len(rows)), 2),
        "downloadMethods": download_methods,
        "multipartOptionCount": multipart_option_count,
        "partialMultipartItems": list(dict.fromkeys(partial_multipart_options))[:20],
        "partialMultipartOptions": partial_multipart_option_count,
        "noCompleteMultipartAlternativeItems": incomplete_only_items[:20],
        "capabilityMetadataConflicts": conflicting_modes[:20],
        "noisyGenreLabels": noisy_genres,
        "mirrorGroupCount": mirror_group_count,
        "maxMirrorsPerGroup": max_mirrors_per_group,
        "hydra43CompatibleUriCount": hydra_compatible_uri_count,
        "hydra43UnsupportedUriCount": hydra_unsupported_uri_count,
        "hydra43CompatibilityPct": round(100.0 * hydra_compatible_uri_count / max(1, hydra_compatible_uri_count + hydra_unsupported_uri_count), 2),
        "hydra43Downloaders": hydra_downloaders,
        "hydra43MultipartHosterUriCount": hydra_multipart_hoster_uris,
        "readiness": readiness,
        "dateKinds": date_kinds,
        "latestSourceDate": latest[2] if latest else None,
        "oldestSampleDate": oldest[2] if oldest else None,
        "freshnessDays": freshness_days,
        "freshnessState": freshness_state,
        "hydraFeedUrls": hydra_feed_urls,
        "suspiciousPackageItems": suspicious_packages[:20],
        "invalidStandaloneRequiresVersionItems": invalid_standalone_requirements[:20],
        "sameVersionDuplicateCanonicals": duplicate_same_version[:20],
        "warnings": warnings,
    }
    return quality, warnings


def _source_operational_warnings(source: str, stats: dict[str, Any], state: dict[str, Any], *, now_ts: float | None = None) -> list[dict[str, str]]:
    """Report operational issues without treating missing optional fields as errors."""
    issues: list[dict[str, str]] = []
    if now_ts is None:
        now_ts = datetime.now(timezone.utc).timestamp()
    successful_at = _parse_time(state.get("last_success_at") or state.get("generated_at"))
    if successful_at is not None and now_ts - successful_at > 21 * 86400:
        days = int((now_ts - successful_at) // 86400)
        issues.append({"source": source, "code": "source_last_success_older_than_21d",
                       "detail": f"last successful scan was {days} day(s) ago; check scan schedule (not evidence of lost games)"})
    if state.get("last_attempt_status") in {"interrupted", "failed", "error"}:
        issues.append({"source": source, "code": "source_last_scan_unsuccessful",
                       "detail": f"last attempt: {state.get('last_attempt_status')}; previous published baseline retained"})
    metrics = stats.get("scan_metrics") if isinstance(stats.get("scan_metrics"), dict) else {}
    parsed = int(metrics.get("parsed") or 0)
    failed = int(metrics.get("failed") or 0)
    if failed >= 20 and parsed + failed > 0 and 100 * failed / (parsed + failed) >= 20:
        issues.append({"source": source, "code": "high_scan_parse_failure_ratio",
                       "detail": f"{failed}/{parsed + failed} scanned candidates failed parsing; inspect per-job error reasons"})
    if metrics.get("container_http_circuit_open") and int(metrics.get("container_http_skipped_circuit") or 0) > 0:
        issues.append({"source": source, "code": "container_resolution_circuit_open",
                       "detail": f"{metrics.get('container_http_skipped_circuit')} container HTTP checks skipped by circuit breaker"})
    filecrypt = int(metrics.get("filecrypt_containers") or 0)
    if filecrypt and not int(metrics.get("filecrypt_resolved") or 0):
        issues.append({"source": source, "code": "filecrypt_resolution_unavailable",
                       "detail": f"0/{filecrypt} sampled filecrypt containers resolved; fallback links preserved"})
    return issues


def build_catalog_sample(*, per_source: int = 20, path: Path | None = None) -> tuple[str, bytes, dict[str, Any]]:
    per_source = max(1, min(int(per_source), 100))
    catalog = path or _catalog_path()
    if not catalog.is_file():
        raise FileNotFoundError(str(catalog))

    header, rows = iter_catalog_items(catalog)
    heaps: dict[str, list[tuple[tuple[int, float, int], int, dict[str, Any], str | None, str | None]]] = {}
    totals: dict[str, int] = {}
    total_items = 0
    catalog_origin_counts: dict[str, dict[str, int]] = {}

    for seq, item in enumerate(rows):
        total_items += 1
        source = str(item.get("source") or item.get("source_id") or "unknown").strip() or "unknown"
        totals[source] = totals.get(source, 0) + 1
        origin = catalog_origin_counts.setdefault(source, {"catalogRows": 0, "hydraImportedRows": 0, "nonHydraRows": 0})
        origin["catalogRows"] += 1
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        origin["hydraImportedRows" if extra.get("hydra_import") else "nonHydraRows"] += 1
        timestamp, date_kind, date_value = _latest_date(item)
        # Dated rows always outrank undated rows. File order is the deterministic
        # fallback for providers that expose no trustworthy source date.
        rank = (1 if timestamp is not None else 0, timestamp or 0.0, seq)
        heap = heaps.setdefault(source, [])
        entry = (rank, seq, item, date_kind, date_value)
        if len(heap) < per_source:
            heapq.heappush(heap, entry)
        elif entry[:2] > heap[0][:2]:
            heapq.heapreplace(heap, entry)

    samples: dict[str, list[dict[str, Any]]] = {}
    redactions = 0
    for source in sorted(heaps, key=str.casefold):
        selected = sorted(heaps[source], key=lambda row: (row[0], row[1]), reverse=True)
        output_rows: list[dict[str, Any]] = []
        for _rank, _seq, item, date_kind, date_value in selected:
            clean, count = _safe_copy(item)
            redactions += count
            if isinstance(clean, dict):
                clean["_audit_sample_date_kind"] = date_kind
                clean["_audit_sample_date"] = date_value
                output_rows.append(clean)
        samples[source] = output_rows

    source_stats = header.get("sourceStats") if isinstance(header.get("sourceStats"), dict) else {}
    source_state = header.get("sourceState") if isinstance(header.get("sourceState"), dict) else {}
    # The header is also derived from external scraper/scan values. Never put its
    # raw diagnostic strings or future provider tokens into a support export.
    safe_source_stats, count = _safe_copy(source_stats)
    redactions += count
    safe_source_state, count = _safe_copy(source_state)
    redactions += count
    safe_identity, count = _safe_copy({
        "identityScan": header.get("identityScan"),
        "identityBinding": header.get("identityBinding"),
        "identityMetadata": header.get("identityMetadata"),
        "dedupe": header.get("dedupe"),
    })
    redactions += count
    sample_quality: dict[str, Any] = {}
    audit_warnings: list[dict[str, str]] = []
    now_ts = datetime.now(timezone.utc).timestamp()
    for source, rows in samples.items():
        quality, warnings = _sample_source_quality(source, rows, totals.get(source, 0), now_ts=now_ts)
        sample_quality[source] = quality
        audit_warnings.extend(warnings)
    operational_warnings = []
    for source_id, stats in source_stats.items():
        if not isinstance(stats, dict):
            continue
        state = source_state.get(source_id) if isinstance(source_state.get(source_id), dict) else {}
        operational_warnings.extend(_source_operational_warnings(source_id, stats, state, now_ts=now_ts))
    audit_warnings.extend(operational_warnings)
    # Manifest rows are *not* necessarily the same population as published source
    # labels: combined Hydra feeds can be attributed to the underlying publisher.
    # Show both counters without asserting that the difference is loss/corruption.
    catalog_counts = {
        source: {**origin, "countScope": "normalized_catalog_source_label"}
        for source, origin in catalog_origin_counts.items()
    }
    for source_id, stats in source_stats.items():
        if isinstance(stats, dict):
            _slug, label = canonical_source_identity(source_id)
            row = catalog_counts.setdefault(label, {"catalogRows": 0, "hydraImportedRows": 0, "nonHydraRows": 0,
                                                    "countScope": "normalized_catalog_source_label"})
            row.setdefault("manifestStats", {})[source_id] = {
                "items": stats.get("items"), "publishedItems": stats.get("published_items"),
                "scope": "original_source_snapshot_before_cross_feed_attribution",
            }
    payload = {
        "schema": _SCHEMA,
        "generatedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "sourceCatalog": {
            "path": "exports/unified/catalog.json" if catalog == EXPORT_CATALOG else str(catalog.name),
            "generatedAt": header.get("generatedAt"),
            "schema": header.get("schema"),
            "sizeBytes": catalog.stat().st_size,
            "totalItems": total_items,
        },
        "selection": {
            "mode": "latest-per-source",
            "perSource": per_source,
            "datePriority": ["updated_at", "published_at", "source_added_at", "release_date", "hydra_date"],
            "scrapedAtExcluded": True,
            "sourceCount": len(samples),
            "sampledItems": sum(len(rows) for rows in samples.values()),
            "redactions": redactions,
        },
        "sourceTotals": totals,
        "catalogProvenance": catalog_counts,
        "sourceStats": safe_source_stats,
        "sourceState": safe_source_state,
        "sampleQuality": sample_quality,
        "auditWarnings": audit_warnings,
        "diagnosticSummary": {
            "warningCount": len(audit_warnings),
            "operationalWarningCount": len(operational_warnings),
            "sampleWarningCount": len(audit_warnings) - len(operational_warnings),
            "catalogCountScope": "published_normalized_catalogue_entries",
            "sourceStatsCountScope": "original_source_manifests",
            "sourceStatsMayDifferFromCatalog": True,
        },
        "identitySummary": safe_identity,
        "sources": samples,
    }
    body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    filename = f"gamesourcehub-catalog-audit-sample-{per_source}xsource-{stamp}.json"
    meta = {
        "sources": len(samples),
        "sampled_items": payload["selection"]["sampledItems"],
        "total_items": total_items,
        "redactions": redactions,
        "warnings": len(audit_warnings),
        "bytes": len(body),
    }
    return filename, body, meta
