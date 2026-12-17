"""Resolved-payload caching with generation-counter invalidation.

When ``SEO_SUITE['CACHE_TTL'] > 0`` the resolver caches the *finalized* metadata
for object-backed resolutions. The key is::

    <prefix>:<site_id>:<language>:<app_label.model_name>:<pk>:v<gen>:p<paths gen>[:<view qualname>][:<request digest>]

``app_label.model_name`` is the *concrete* model's lower-cased label, so a proxy and its concrete model share
keys and counters. A per-object generation counter is bumped on save/delete,
so a single ``incr`` invalidates every site/language/view/host variant at
once — no need to enumerate keys. With multi-table inheritance a change also
bumps the counters of the instance's parents and of the children that share
its primary key. A global "paths" counter is folded into every key and bumped
when a path rule changes, because a path cannot be mapped back to objects.

Only objects that can be invalidated are cached: instances of
:class:`~seo_suite.providers.model_mixin.SeoModelMixin` and instances of models
listed in ``SEO_SUITE['OBJECT_MODELS']`` (compared by concrete model).
Resolutions with no stable object identity (list pages, model-less views) are
not cached here.

Counters never expire (``timeout=None``) and are seeded with the current time
in microseconds, so a counter recreated after eviction starts above every value
it had before and an old entry can never match again. Invalidation runs after
the surrounding transaction commits (``transaction.on_commit``), so a concurrent
request cannot store pre-commit data under the new generation. A cache error at
that point is logged, never raised: the data has already committed.

The read path is failure-isolated too: a cache error while a page renders
(reading a counter, ``get`` or ``set`` of an entry, the path-rule lookup, the
robots.txt body) is logged and the request is served uncached, as with
``CACHE_TTL = 0``. See :func:`_log_cache_error` for how often that is logged.

Django's cache pickles values, so ``cache.get`` returns a fresh copy each call;
per-request signal mutation of the returned metadata never corrupts the cache.

The code lives in submodules, one per responsibility; every name is importable
from ``seo_suite.cache`` as before:

* :mod:`.backend`: the cache alias and key prefix, read-path failure isolation,
  generation counters, after-commit bumps (shared by every cache in the package);
* :mod:`.identity`: what may be cached (labels, the ``OBJECT_MODELS`` allowlist,
  object identity, multi-table helpers);
* :mod:`.resolution`: resolution keys, the per-object and path-rule counters,
  the path-rule lookup cache;
* :mod:`.invalidation`: what a change makes stale and the signal receivers;
* :mod:`.robots`: the robots.txt body cache;
* :mod:`.redirects`: the redirect lookup cache.

Patch a function where it is looked up, i.e. in its submodule
(``seo_suite.cache.backend._cache``), not here.
"""

from __future__ import annotations

from importlib import import_module

from .backend import (
    CACHE_ERROR_LOG_INTERVAL,
    _after_commit,
    _bump_counter,
    _bump_counters,
    _bump_existing_counter,
    _cache,
    _error_log_lock,
    _log_cache_error,
    _prefix,
    _read_counter,
    _reset_cache_error_log,
    _safe_get,
    _safe_set,
    _seed,
    _seed_lock,
    cache_enabled,
    logger,
)
from .identity import (
    _allowed_labels,
    _allowlist,
    _ancestor_identities,
    _apps_ready,
    _concrete_label,
    _is_cached_model,
    _is_invalidatable,
    _model_label,
    _pk_parent_chain,
    _with_pk_descendants,
    is_allowlisted,
    object_identity,
)
from .invalidation import (
    _DELETE_UID,
    _SAVE_UID,
    _connect_model,
    _connected_models,
    _disconnect_model,
    _invalidate_identities,
    _invalidation_identities,
    _is_migration_state_model,
    _lineage_labels,
    _on_class_prepared,
    _on_invalidate_signal,
    _on_model_change,
    _on_object_rule_change,
    _on_setting_changed,
    _sync_model_receivers,
    _wants_receivers,
    connect_invalidation,
    connect_object_rule_invalidation,
    invalidate,
    invalidate_instance,
)
from .redirects import (
    REDIRECT_CACHE_FORMAT,
    _redirects_key,
    invalidate_redirects,
    redirect_lookup,
    redirects_generation,
    safe_redirects_generation,
)
from .resolution import (
    PATH_RULE_MISS,
    _generation,
    _generation_key,
    _on_path_rule_change,
    _paths_key,
    _request_digest,
    cache_get,
    cache_set,
    connect_path_rule_invalidation,
    invalidate_paths,
    make_key,
    path_rule_key,
    path_rule_lookup,
    paths_generation,
)
from .robots import (
    _on_robots_change,
    _robots_gen,
    _robots_gen_key,
    _robots_key_or_none,
    connect_robots_invalidation,
    invalidate_robots,
    robots_body,
    robots_cache_enabled,
    robots_cache_key,
)

__all__ = [
    "CACHE_ERROR_LOG_INTERVAL",
    "PATH_RULE_MISS",
    "REDIRECT_CACHE_FORMAT",
    "cache_enabled",
    "cache_get",
    "cache_set",
    "connect_invalidation",
    "connect_object_rule_invalidation",
    "connect_path_rule_invalidation",
    "connect_robots_invalidation",
    "invalidate",
    "invalidate_instance",
    "invalidate_paths",
    "invalidate_redirects",
    "invalidate_robots",
    "is_allowlisted",
    "logger",
    "make_key",
    "object_identity",
    "path_rule_key",
    "path_rule_lookup",
    "paths_generation",
    "redirect_lookup",
    "redirects_generation",
    "robots_body",
    "robots_cache_enabled",
    "robots_cache_key",
    "safe_redirects_generation",
    # Private helpers, re-exported because other modules and tests import them from here.
    "_DELETE_UID",
    "_SAVE_UID",
    "_after_commit",
    "_allowed_labels",
    "_allowlist",
    "_ancestor_identities",
    "_apps_ready",
    "_bump_counter",
    "_bump_counters",
    "_bump_existing_counter",
    "_cache",
    "_concrete_label",
    "_connect_model",
    "_connected_models",
    "_disconnect_model",
    "_error_log_lock",
    "_generation",
    "_generation_key",
    "_invalidate_identities",
    "_invalidation_identities",
    "_is_cached_model",
    "_is_invalidatable",
    "_is_migration_state_model",
    "_lineage_labels",
    "_log_cache_error",
    "_model_label",
    "_on_class_prepared",
    "_on_invalidate_signal",
    "_on_model_change",
    "_on_object_rule_change",
    "_on_path_rule_change",
    "_on_robots_change",
    "_on_setting_changed",
    "_paths_key",
    "_pk_parent_chain",
    "_prefix",
    "_read_counter",
    "_redirects_key",
    "_request_digest",
    "_reset_cache_error_log",
    "_robots_gen",
    "_robots_gen_key",
    "_robots_key_or_none",
    "_safe_get",
    "_safe_set",
    "_seed",
    "_seed_lock",
    "_sync_model_receivers",
    "_wants_receivers",
    "_with_pk_descendants",
]

#: Module state that its submodule rebinds (``global``). Not copied here, where it
#: would go stale: reading ``seo_suite.cache.<name>`` returns the current value.
_LIVE_STATE = {
    "_next_error_log": "backend",
    "_last_seed": "backend",
    "_allowed_memo": "identity",
    "_cached_labels": "invalidation",
    "_pk_children": "invalidation",
    "_paths_tracked": "resolution",
    "_redirects_local_generation": "redirects",
}


def __getattr__(name: str):
    module = _LIVE_STATE.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f"{__name__}.{module}"), name)


def __dir__():
    return sorted(set(globals()) | set(_LIVE_STATE))
