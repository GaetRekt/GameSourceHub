"""A year stated in a source title, contradicted by the game the releases are bound to (0.1.400).

GameDeck GD-GSH-IDENTITY-20261129 asked that a title-only identity is not held as strong when
what the release says contradicts the game found. Measured on the catalogue of 29 November
2026: 230 groups whose source title states « (YYYY) » were bound to a game dated more than a
year away. For 145 the title-and-year lookup returns the same game (re-releases, ports). For
44 it designates another game of that name, released the stated year: « Alone in the Dark
(2024) » bound to the game of 1992, « Dead Space Remake (2023) » to the game of 2008,
« Syndicate (2012) » to « Syndicate Plus » of 1994.

Those identities are not changed here, and neither are their bindings. The doubt is written
at the very end of the export: the releases say « to verify » (confidence under the automatic
threshold, method ending with the reason) and a review note names the game the year
designates. A person approves, corrects or locks; the mark then stays away.

Two steps, because the identity of a release is settled long after the provider pass:

- ``detect`` runs in the provider pass, where the title-and-year lookup is available. It
  writes nothing.
- ``settle`` runs once every reconcile step of the export is done, and marks the releases
  only where the identity that was contradicted is still the one they have.

What two unpublished versions taught, the same day:

- 0.1.400 marked the binding during the provider pass. The later steps rebuilt the identity
  of most releases from sibling titles: the exported catalogue carried the mark for 8
  releases out of 42 groups.
- 0.1.401 marked releases and bindings at the end. A binding under 0.90 is « untrusted » for
  the whole pipeline: at the next pass the provider pass looked 13 of them up again and
  rebound them to the designated game, with a Steam app that no longer matched for some of
  their siblings. A binding is therefore never touched: the doubt lives on the exported
  releases and in the review note only.

The system of a release is not used: 853 native-looking Linux packages are bound to games IGDB
does not list on Linux, and nearly all of those identities are right.
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Iterable

TOKEN = "stated_year_contradiction"
NOTE_PREFIX = "Année indiquée par la source"
LOW_CONFIDENCE = 0.6
RESTORED_CONFIDENCE = 0.99
_PAREN_YEAR = re.compile(r"\(((?:19|20)\d{2})\)")
_HUMAN_REVIEW = {"approved", "validated", "valid", "accept", "accepted", "rejected", "reject", "rejet", "denied"}
_STRONG_NAMESPACES = ("steam_appid", "igdb_id", "gog_product_id", "epic_id")
_POSITIVE_KINDS = {"exact", "exact_year", "exact_parent", "alias_exact", "exact_cross_platform",
                   "fallback_exact", "fallback_exact_year", "fallback_exact_parent", "fallback_alias_exact"}


def _tokens(method: Any) -> list[str]:
    return [part for part in str(method or "").split("+") if part]


def without_token(method: Any) -> str:
    return "+".join(part for part in _tokens(method) if part != TOKEN)


def with_token(method: Any) -> str:
    return "+".join(_tokens(without_token(method)) + [TOKEN])


def _plausible(year: int) -> bool:
    return 1970 <= year <= time.gmtime().tm_year + 1


def stated_year(rows: Iterable[Any], source_title: Callable[[Any], str]) -> tuple[int | None, Any]:
    """The single year the releases of a group state in parentheses, and a release that states it."""
    found: dict[int, Any] = {}
    for item in rows:
        match = _PAREN_YEAR.search(source_title(item) or "")
        if match and _plausible(int(match.group(1))):
            found.setdefault(int(match.group(1)), item)
    if len(found) != 1:
        return None, None
    year, item = next(iter(found.items()))
    return year, item


def is_ours(review: dict[str, Any] | None) -> bool:
    return bool(review) and str(review.get("note") or "").startswith(NOTE_PREFIX)


def _human(review: dict[str, Any] | None) -> bool:
    if not review or is_ours(review):
        return False
    return str(review.get("status") or "").strip().lower() in _HUMAN_REVIEW or bool(str(review.get("note") or "").strip())


def detect(groups: dict[str, list[Any]], *, bindings: dict[str, dict[str, Any]], reviews: dict[str, dict[str, Any]],
           binding_key: Callable[[str], str], strong_ids: Callable[[Any], dict[str, str]], source_title: Callable[[Any], str],
           lookup: Callable[[list[tuple[str, Any, int]]], tuple[dict[str, tuple[str, str]], bool]],
           years_for: Callable[[list[str]], dict[str, int]]) -> dict[str, Any]:
    """Find the groups whose stated year designates another game than the one they are bound to.

    ``lookup`` takes (binding key, release, year) triples and returns the game designated for each
    key with the kind of match, plus whether every answer could be read. ``years_for`` returns
    the year of first release of IGDB games. Nothing is written.
    """
    stats = {"stated": 0, "checked": 0, "confirmed_same": 0, "skipped_human": 0}
    candidates: dict[str, tuple[int, Any, dict[str, Any]]] = {}
    for norm, rows in groups.items():
        key = binding_key(norm)
        row = bindings.get(key)
        if not row or not row.get("igdb_id") or bool(row.get("locked")):
            continue
        year, item = stated_year(rows, source_title)
        if not year:
            continue
        stats["stated"] += 1
        if _human(reviews.get(key)):
            stats["skipped_human"] += 1
            continue
        tokens = _tokens(row.get("match_method"))
        if any(t == "manual" or "strong_id" in t or t.startswith("verified") or t.startswith("reviewed") for t in tokens):
            continue
        if any(strong_ids(r).get(ns) for r in rows for ns in _STRONG_NAMESPACES):
            continue
        candidates[key] = (year, item, row)

    bound_years = years_for(sorted({str(row["igdb_id"]) for _year, _item, row in candidates.values()})) if candidates else {}
    doubtful = {
        key: value for key, value in candidates.items()
        if bound_years.get(str(value[2]["igdb_id"])) and abs(bound_years[str(value[2]["igdb_id"])] - value[0]) > 1
    }
    stats["checked"] = len(doubtful)
    designated, complete = lookup([(key, item, year) for key, (year, item, _row) in doubtful.items()]) if doubtful else ({}, True)
    other_ids = sorted({gid for key, (gid, kind) in designated.items()
                        if kind in _POSITIVE_KINDS and str(gid) != str(doubtful[key][2]["igdb_id"])})
    other_years = years_for(other_ids) if other_ids else {}

    contradicted: dict[str, dict[str, Any]] = {}
    for key, (year, _item, row) in doubtful.items():
        gid, kind = designated.get(key, ("", ""))
        if not gid or kind not in _POSITIVE_KINDS:
            continue
        if str(gid) == str(row["igdb_id"]):
            stats["confirmed_same"] += 1
            continue
        other_year = other_years.get(str(gid))
        if other_year and abs(other_year - year) <= 1:
            contradicted[key] = {"year": year, "bound": str(row["igdb_id"]), "bound_year": bound_years[str(row["igdb_id"])],
                                 "other": str(gid), "other_year": other_year}
    stats["contradicted"] = len(contradicted)
    return {**stats, "complete": bool(complete), "keys": contradicted}


def _note(info: dict[str, Any]) -> str:
    return (f"{NOTE_PREFIX} : {info['year']}. Le jeu lié (IGDB {info['bound']}) date de {info['bound_year']} ; "
            f"la recherche par titre et année désigne IGDB {info['other']}, sorti en {info['other_year']}.")


def settle(decision: dict[str, Any] | None, groups: dict[str, list[Any]], *, bindings: dict[str, dict[str, Any]],
           reviews: dict[str, dict[str, Any]], binding_key: Callable[[str], str],
           binding_ids: Callable[[dict[str, Any] | None], dict[str, str]], item_igdb: Callable[[Any], str | None],
           mark_item: Callable[[Any], None], unmark_item: Callable[[Any], bool], upsert_binding: Callable[..., None],
           upsert_review: Callable[..., None], delete_review: Callable[[str], None],
           emit: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Mark the releases whose contradicted identity is still the one they have; touch no binding.

    ``groups`` are the releases as they stand after every reconcile step. A mark that no
    longer holds is lifted, unless the lookup of this pass could not be read: then the marks
    of the previous pass (the review notes written here) stand.
    """
    stats = {"marked": 0, "newly_marked": 0, "identity_changed_since": 0, "lifted": 0, "kept_unread": 0,
             "releases_marked": 0, "bindings_cleaned": 0, "releases_cleaned": 0}
    decision = decision if isinstance(decision, dict) else {}
    contradicted = dict(decision.get("keys") or {})
    complete = bool(decision.get("complete"))
    by_key = {binding_key(norm): rows for norm, rows in groups.items()}

    wanted: dict[str, dict[str, Any] | None] = dict(contradicted)
    if not complete:
        # Lookup unread this pass: yesterday's notes stand, nothing new is decided about them.
        for key, review in reviews.items():
            if key not in wanted and is_ours(review):
                wanted[key] = None

    marked: set[str] = set()
    for key, info in wanted.items():
        rows = by_key.get(key) or []
        row = bindings.get(key)
        bound = str((info or {}).get("bound") or (row or {}).get("igdb_id") or "")
        if not rows or not row or bool(row.get("locked")) or not bound or {str(item_igdb(r) or "") for r in rows} != {bound}:
            if info is not None:
                stats["identity_changed_since"] += 1
            continue
        for item in rows:
            mark_item(item)
        stats["releases_marked"] += len(rows)
        known = is_ours(reviews.get(key))
        if info is not None and str((reviews.get(key) or {}).get("note") or "") != _note(info):
            upsert_review(key, "needs_review", note=_note(info))
        marked.add(key)
        if info is None:
            stats["kept_unread"] += 1
        else:
            stats["marked"] += 1
            stats["newly_marked"] += 0 if known else 1

    for key, review in list(reviews.items()):
        if key not in marked and is_ours(review):
            delete_review(key)
            stats["lifted"] += 1
    # Bindings marked by the two unpublished versions: back to an ordinary, trusted row.
    for key, row in list(bindings.items()):
        if TOKEN not in _tokens(row.get("match_method")) or bool(row.get("locked")):
            continue
        confidence = float(row.get("confidence") or 0)
        upsert_binding(key, str(row.get("canonical_title") or ""), binding_ids(row),
                       confidence=RESTORED_CONFIDENCE if confidence <= LOW_CONFIDENCE else confidence,
                       match_method=without_token(row.get("match_method")) or "unknown", locked=False)
        stats["bindings_cleaned"] += 1
    # A release that took the mark from such a binding and is not marked today.
    for key, rows in by_key.items():
        if key not in marked:
            stats["releases_cleaned"] += sum(1 for item in rows if unmark_item(item))
    if emit and (stats["marked"] or stats["lifted"] or stats["kept_unread"]):
        emit(f"Année indiquée : {stats['marked']} identité(s) à vérifier ({stats['newly_marked']} nouvelle(s)), {stats['lifted']} levée(s)")
    return stats
