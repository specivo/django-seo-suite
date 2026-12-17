"""The cache backend, read-path failure isolation, generation counters and after-commit bumps.

Shared by every cache in the package (resolution, path rules, robots.txt,
redirects, sitemaps, preferences).
"""

from __future__ import annotations

import logging
import threading
import time

from django.core.cache import caches
from django.db import transaction

from ..conf import get_settings

logger = logging.getLogger("seo_suite")


def cache_enabled() -> bool:
    return get_settings()["CACHE_TTL"] > 0


def _cache():
    return caches[get_settings()["CACHE_BACKEND"]]


def _prefix() -> str:
    return get_settings()["CACHE_KEY_PREFIX"]


# --- read-path failure isolation ------------------------------------------------

#: Seconds during which further read-path cache errors in this process are not logged.
CACHE_ERROR_LOG_INTERVAL = 60.0

_error_log_lock = threading.Lock()
_next_error_log = 0.0  # time.monotonic() value; 0 means "log the next error"


def _log_cache_error(action: str) -> None:
    """Log a read-path cache error at WARNING with its traceback, at most once per interval.

    Call it from an ``except`` block. A cache server that is down fails on every
    request, and several times per request, so only the first error in each
    :data:`CACHE_ERROR_LOG_INTERVAL` window is logged per process; the rest are dropped.
    """
    global _next_error_log
    now = time.monotonic()
    with _error_log_lock:
        if now < _next_error_log:
            return
        _next_error_log = now + CACHE_ERROR_LOG_INTERVAL
    logger.warning(
        "seo_suite: cache error while %s; serving uncached (further cache errors are not logged for %g s)",
        action,
        CACHE_ERROR_LOG_INTERVAL,
        exc_info=True,
    )


def _reset_cache_error_log() -> None:
    """Log the next read-path cache error even inside the interval (tests)."""
    global _next_error_log
    with _error_log_lock:
        _next_error_log = 0.0


def _safe_get(key: str, action: str):
    """``cache.get(key)``, or ``None`` (a miss) when the backend fails."""
    try:
        return _cache().get(key)
    except Exception:  # noqa: BLE001 - a down cache must not break the page
        _log_cache_error(action)
        return None


def _safe_set(key: str, value, timeout, action: str) -> None:
    """``cache.set(...)``; a backend failure is logged and the value is just not stored."""
    try:
        _cache().set(key, value, timeout)
    except Exception:  # noqa: BLE001 - a down cache must not break the page
        _log_cache_error(action)


# --- generation counters ------------------------------------------------------

_seed_lock = threading.Lock()
_last_seed = 0


def _seed() -> int:
    """A fresh counter start value: wall-clock microseconds, strictly increasing in-process."""
    global _last_seed
    with _seed_lock:
        _last_seed = max(time.time_ns() // 1000, _last_seed + 1)
        return _last_seed


def _read_counter(key: str) -> int:
    cache = _cache()
    value = cache.get(key)
    if value is None:
        cache.add(key, _seed(), timeout=None)
        value = cache.get(key)
    return 0 if value is None else value  # None only on backends that store nothing (DummyCache)


def _bump_counter(key: str) -> None:
    cache = _cache()
    cache.add(key, _seed(), timeout=None)
    try:
        cache.incr(key)
    except ValueError:  # evicted between add and incr
        cache.set(key, _seed(), timeout=None)


def _bump_existing_counter(key: str) -> None:
    """Increment ``key`` only if it exists.

    A missing counter means nothing was cached under it: a reader creates the
    counter while it builds a key, and one created later starts from a newer seed.
    Used for related identities, so a parent's save writes no permanent key for
    every child label that has no row or no cached entry.
    """
    try:
        _cache().incr(key)
    except ValueError:
        pass


def _bump_counters(keys: list[str], related_keys: list[str] = ()) -> None:
    for key in keys:
        _bump_counter(key)
    for key in related_keys:
        _bump_existing_counter(key)


def _after_commit(func, using=None) -> None:
    """Run ``func`` once the transaction on ``using`` commits (immediately if none is open).

    An error in ``func`` (a cache outage) is logged, never raised: the data has
    committed by then, and raising would make a successful save look failed.
    Entries cached before the change then live until ``CACHE_TTL`` runs out.
    """

    def guarded():
        try:
            func()
        except Exception:  # noqa: BLE001 - the write has committed; the cache must not undo that
            logger.exception("seo_suite: cache invalidation failed; cached metadata may be stale until it expires")

    transaction.on_commit(guarded, using=using)
