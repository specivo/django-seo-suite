"""The resolution cache: keys, the per-object and path-rule counters, and the path-rule lookup cache.

Key of a cached resolution::

    <prefix>:<site_id>:<language>:<app_label.model_name>:<pk>:v<gen>:p<paths gen>[:<view qualname>][:<request digest>]

The per-object counter (``v``) is bumped by :mod:`.invalidation`; the global
path-rule counter (``p``) by :func:`invalidate_paths` when a path rule changes,
because a path cannot be mapped back to objects.
"""

from __future__ import annotations

import hashlib

from ..conf import get_settings
from ..providers import Context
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
from .identity import _is_invalidatable, object_identity

# --- per-object counter -------------------------------------------------------


def _generation_key(app_model: str, pk) -> str:
    return f"{_prefix()}:gen:{app_model}:{pk}"


def _generation(app_model: str, pk) -> int:
    return _read_counter(_generation_key(app_model, pk))


# --- path-rule counter --------------------------------------------------------

_paths_tracked = False


def _paths_key() -> str:
    return f"{_prefix()}:gen:paths"


def paths_generation() -> int:
    """Current value of the global path-rule counter (0 when no path-rule model is wired)."""
    if not _paths_tracked:
        return 0
    return _read_counter(_paths_key())


def invalidate_paths(using=None) -> None:
    """Expire every cached resolution after a path rule changes (runs on commit)."""
    _after_commit(lambda: _bump_counter(_paths_key()), using=using)


def connect_path_rule_invalidation(model) -> None:
    """Expire all cached resolutions whenever a row of ``model`` (an ``AbstractSeoPath``) changes.

    Also switches on reading the paths counter in :func:`make_key`. Called for the
    shipped ``SeoPath``; call it from your own ``AppConfig.ready()`` for a concrete
    subclass of ``AbstractSeoPath``.
    """
    global _paths_tracked
    from django.db.models.signals import post_delete, post_save

    _paths_tracked = True
    uid = f"seo_suite_path_rule_{model._meta.label_lower}"
    post_save.connect(_on_path_rule_change, sender=model, dispatch_uid=f"{uid}_save")
    post_delete.connect(_on_path_rule_change, sender=model, dispatch_uid=f"{uid}_delete")


def _on_path_rule_change(sender, instance, **kwargs):
    invalidate_paths(using=kwargs.get("using"))


# --- keys ---------------------------------------------------------------------


def _request_digest(context: Context) -> str | None:
    request = context.request
    if request is None:
        return None
    raw = f"{request.scheme}|{request.get_host()}|{context.path or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def make_key(context: Context) -> str | None:
    """Cache key for this resolution, or ``None`` when it must not be cached.

    ``None`` too when the generation counters cannot be read (cache backend down).
    """
    ident = object_identity(context)
    if ident is None or not _is_invalidatable(context.object):
        return None
    try:
        digest = _request_digest(context)
    except Exception:  # noqa: BLE001 - e.g. DisallowedHost: just don't cache
        return None
    app_model, pk = ident
    try:
        generations = f"v{_generation(app_model, pk)}", f"p{paths_generation()}"
    except Exception:  # noqa: BLE001 - a down cache must not break the page
        _log_cache_error("reading the generation counters")
        return None
    parts = [_prefix(), str(context.site_id), str(context.language), app_model, str(pk), *generations]
    if context.view is not None:
        parts.append(type(context.view).__qualname__)
    if digest is not None:
        parts.append(digest)
    return ":".join(parts)


#: Stored for a path lookup that found no rule, so "no rule" is cached too.
PATH_RULE_MISS = "-"


def path_rule_key(site_id, language, paths, generation: int | None = None) -> str:
    """Cache key for a ``PathProvider`` lookup.

    ``<prefix>:pathrule:p<paths gen>:<digest of site id, language, candidate paths in order>``.
    Saving or deleting a path rule bumps the paths generation, so every key
    built before the change becomes unreachable.
    """
    # Order matters: the first path is the full path, which wins a tie.
    raw = "\x00".join([str(site_id), language or "", *paths])
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    if generation is None:
        generation = paths_generation()
    return f"{_prefix()}:pathrule:p{generation}:{digest}"


def path_rule_lookup(site_id, language, paths, compute):
    """Return the cached ``PathProvider`` result, or ``compute()`` it and cache it.

    ``compute`` returns a partial ``SeoMetadata`` or ``None`` (no rule); ``None``
    is stored as :data:`PATH_RULE_MISS`. With ``CACHE_TTL = 0`` this just calls
    ``compute()``; so does a cache backend error, which is logged.
    """
    if not cache_enabled():
        return compute()
    try:
        generation = paths_generation()
    except Exception:  # noqa: BLE001 - a down cache must not break the page
        _log_cache_error("reading the path-rule generation")
        return compute()
    key = path_rule_key(site_id, language, paths, generation)
    cached = _safe_get(key, "looking up a path rule")
    if cached is not None:
        return None if cached == PATH_RULE_MISS else cached
    result = compute()
    _safe_set(key, PATH_RULE_MISS if result is None else result, get_settings()["CACHE_TTL"], "storing a path rule")
    return result


def cache_get(key: str):
    """The cached resolution under ``key``; ``None`` on a miss or a cache backend error (logged)."""
    return _safe_get(key, "reading cached metadata")


def cache_set(key: str, value) -> None:
    """Store a resolution for ``CACHE_TTL``; a cache backend error is logged, not raised."""
    _safe_set(key, value, get_settings()["CACHE_TTL"], "storing cached metadata")
