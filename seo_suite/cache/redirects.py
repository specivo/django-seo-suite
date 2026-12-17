"""The redirect lookup cache (``seo_suite.contrib.redirects``).

One generation counter for every redirect rule. Lookup results are cached under
keys that carry it, so bumping it expires them all. Bulk writes (import,
flatten) send no signals and call :func:`invalidate_redirects` once themselves.
Without a cache the counter lives in this process only: it still tells the
in-process regex memo that a rule changed here.
"""

from __future__ import annotations

import hashlib

from ..conf import get_settings
from .backend import (
    _after_commit,
    _bump_counter,
    _log_cache_error,
    _prefix,
    _read_counter,
    _safe_get,
    _safe_set,
    cache_enabled,
)

#: Format of the cached redirect values. Bump it when what is cached changes
#: shape, so entries written by an older version are never read.
REDIRECT_CACHE_FORMAT = "r1"

_redirects_local_generation = 0


def _redirects_key() -> str:
    return f"{_prefix()}:gen:redirects"


def redirects_generation() -> int:
    """The current redirect-rule generation: the shared counter with caching on, else the process counter.

    Raises when the cache backend fails; :func:`redirect_lookup` handles that.
    """
    if cache_enabled():
        return _read_counter(_redirects_key())
    return _redirects_local_generation


def safe_redirects_generation() -> int | None:
    """:func:`redirects_generation`, or ``None`` (logged) when the cache backend fails."""
    try:
        return redirects_generation()
    except Exception:  # noqa: BLE001 - a down cache must not break the page
        _log_cache_error("reading the redirect generation")
        return None


def invalidate_redirects(using=None) -> None:
    """Expire every cached redirect lookup after rules change (runs on commit)."""

    def bump() -> None:
        global _redirects_local_generation
        _redirects_local_generation += 1
        if cache_enabled():
            _bump_counter(_redirects_key())

    _after_commit(bump, using=using)


def redirect_lookup(parts, compute, *, generation: int | None = None):
    """The cached result of a redirect lookup named by ``parts``, or ``compute()`` it and cache it.

    ``compute`` returns the value to cache. ``None`` (no rule) is not cached:
    every distinct 404 path would otherwise take a cache entry. With caching
    off, or when the cache backend fails (logged), this just calls ``compute()``.
    """
    if not cache_enabled():
        return compute()
    if generation is None:
        generation = safe_redirects_generation()
        if generation is None:
            return compute()
    raw = "\x00".join(str(part) for part in parts)
    digest = hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()[:32]
    key = f"{_prefix()}:redir:{REDIRECT_CACHE_FORMAT}:g{generation}:{digest}"
    cached = _safe_get(key, "looking up a redirect")
    if cached is not None:
        return cached
    result = compute()
    if result is not None:
        _safe_set(key, result, get_settings()["CACHE_TTL"], "storing a redirect lookup")
    return result
