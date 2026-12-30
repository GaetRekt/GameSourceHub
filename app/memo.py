"""Bounded memoization for pure, string-only normalisation helpers.

The identity pipeline normalises the same release titles many times per rebuild
(``lookup_title`` alone was called ~150 times per release in v0.1.119). Every helper
decorated here must be a *pure* function of hashable arguments: same input, same
output, no I/O and no dependency on mutable module state.

Mutable return values are never shared with callers: list results are stored as
tuples and returned as fresh lists, dict results are returned as shallow copies.
Caches are cleared after each unified build (``clear_all``) so memory stays bounded
to one catalogue pass and a long-running process never keeps stale entries.
"""
from __future__ import annotations

import functools
import os
from typing import Any, Callable

_REGISTRY: list[Any] = []


def _default_maxsize() -> int:
    """0.1.454: 1<<19 entries per cache (``GSH_MEMO_MAXSIZE`` to change it).

    With 1<<17 the largest title caches of a 126 000-release catalogue evicted entries
    they needed again a few passes later (the identity passes walk every release several
    times): each eviction recomputed a normalisation. The caches are emptied after the
    family passes and before the exports, so the larger bound only lasts for the passes
    that reuse it."""
    raw = str(os.getenv("GSH_MEMO_MAXSIZE", "") or "").strip()
    try:
        value = int(raw) if raw else 1 << 19
    except ValueError:
        value = 1 << 19
    return max(1024, value)


DEFAULT_MAXSIZE = _default_maxsize()


def _register(cached: Any) -> None:
    _REGISTRY.append(cached)


def memoize(maxsize: int = DEFAULT_MAXSIZE) -> Callable:
    """Memoize a pure function returning an immutable value (str, int, tuple, None)."""

    def deco(fn: Callable) -> Callable:
        cached = functools.lru_cache(maxsize=maxsize)(fn)
        _register(cached)
        return cached

    return deco


def memoize_list(maxsize: int = DEFAULT_MAXSIZE) -> Callable:
    """Memoize a pure function returning a list; callers always get a new list."""

    def deco(fn: Callable) -> Callable:
        @functools.lru_cache(maxsize=maxsize)
        def _cached(*args: Any, **kwargs: Any) -> tuple:
            return tuple(fn(*args, **kwargs))

        _cached.__qualname__ = getattr(fn, "__qualname__", _cached.__qualname__)  # readable diagnostics
        _cached.__module__ = getattr(fn, "__module__", _cached.__module__)
        _register(_cached)

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> list:
            return list(_cached(*args, **kwargs))

        wrapper.cache_clear = _cached.cache_clear  # type: ignore[attr-defined]
        wrapper.cache_info = _cached.cache_info  # type: ignore[attr-defined]
        return wrapper

    return deco


def memoize_dict(maxsize: int = DEFAULT_MAXSIZE) -> Callable:
    """Memoize a pure function returning a flat dict; callers get a shallow copy."""

    def deco(fn: Callable) -> Callable:
        cached = functools.lru_cache(maxsize=maxsize)(fn)
        _register(cached)

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> dict:
            return dict(cached(*args, **kwargs))

        wrapper.cache_clear = cached.cache_clear  # type: ignore[attr-defined]
        wrapper.cache_info = cached.cache_info  # type: ignore[attr-defined]
        return wrapper

    return deco


def clear_all() -> None:
    for cached in _REGISTRY:
        try:
            cached.cache_clear()
        except Exception:
            pass


def stats() -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for cached in _REGISTRY:
        try:
            info = cached.cache_info()
        except Exception:
            continue
        name = getattr(cached, "__qualname__", None) or getattr(cached, "__name__", "?")
        out[str(name)] = {"hits": info.hits, "misses": info.misses, "size": info.currsize}
    return out
