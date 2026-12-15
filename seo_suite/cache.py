"""Resolved-payload caching with generation-counter invalidation.

When ``SEO_SUITE['CACHE_TTL'] > 0`` the resolver caches the *finalized* metadata
for object-backed resolutions. The key is::

    <prefix>:<site_id>:<language>:<app_label.model_name>:<pk>:v<gen>:p<paths gen>[:<view qualname>][:<request digest>]

A per-object generation counter is bumped on save/delete, so a single ``incr``
invalidates every site/language/view/host variant at once — no need to
enumerate keys. A global "paths" counter is folded into every key and bumped
when a path rule changes, because a path cannot be mapped back to objects.

Only objects that can be invalidated are cached: instances of
:class:`~seo_suite.providers.model_mixin.SeoModelMixin` and instances of models
listed in ``SEO_SUITE['OBJECT_MODELS']``. Resolutions with no stable object
identity (list pages, model-less views) are not cached here.

Counters never expire (``timeout=None``) and are seeded with the current time
in microseconds, so a counter recreated after eviction starts above every value
it had before and an old entry can never match again. Invalidation runs after
the surrounding transaction commits (``transaction.on_commit``), so a concurrent
request cannot store pre-commit data under the new generation.

Django's cache pickles values, so ``cache.get`` returns a fresh copy each call;
per-request signal mutation of the returned metadata never corrupts the cache.
"""

from __future__ import annotations

import hashlib
import threading
import time

from django.core.cache import caches
from django.db import transaction

from .conf import get_settings
from .providers import Context


def cache_enabled() -> bool:
    return get_settings()["CACHE_TTL"] > 0


def _cache():
    return caches[get_settings()["CACHE_BACKEND"]]


def _prefix() -> str:
    return get_settings()["CACHE_KEY_PREFIX"]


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


def _after_commit(func, using=None) -> None:
    """Run ``func`` once the transaction on ``using`` commits (immediately if none is open)."""
    transaction.on_commit(func, using=using)


# --- what may be cached -------------------------------------------------------


def _model_label(obj) -> str | None:
    meta = getattr(obj, "_meta", None)
    if meta is None:
        return None
    return f"{meta.app_label}.{meta.model_name}"


def is_allowlisted(label: str) -> bool:
    """``True`` when ``app_label.model_name`` is in ``SEO_SUITE['OBJECT_MODELS']`` (case-insensitive)."""
    allow = get_settings()["OBJECT_MODELS"] or []
    return label in {item.lower() for item in allow}


def _is_invalidatable(obj) -> bool:
    from .providers.model_mixin import SeoModelMixin

    if isinstance(obj, SeoModelMixin):
        return True
    label = _model_label(obj)
    return label is not None and is_allowlisted(label)


def object_identity(context: Context) -> tuple[str, object] | None:
    obj = context.object
    if obj is None:
        return None
    pk = getattr(obj, "pk", None)
    label = _model_label(obj)
    if pk is None or label is None:
        return None
    return (label, pk)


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


# --- keys ---------------------------------------------------------------------


def _request_digest(context: Context) -> str | None:
    request = context.request
    if request is None:
        return None
    raw = f"{request.scheme}|{request.get_host()}|{context.path or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def make_key(context: Context) -> str | None:
    """Cache key for this resolution, or ``None`` when it must not be cached."""
    ident = object_identity(context)
    if ident is None or not _is_invalidatable(context.object):
        return None
    try:
        digest = _request_digest(context)
    except Exception:  # noqa: BLE001 - e.g. DisallowedHost: just don't cache
        return None
    app_model, pk = ident
    parts = [
        _prefix(),
        str(context.site_id),
        str(context.language),
        app_model,
        str(pk),
        f"v{_generation(app_model, pk)}",
        f"p{paths_generation()}",
    ]
    if context.view is not None:
        parts.append(type(context.view).__qualname__)
    if digest is not None:
        parts.append(digest)
    return ":".join(parts)


#: Stored for a path lookup that found no rule, so "no rule" is cached too.
PATH_RULE_MISS = "-"


def path_rule_key(site_id, language, paths) -> str:
    """Cache key for a ``PathProvider`` lookup.

    ``<prefix>:pathrule:p<paths gen>:<digest of site id, language, candidate paths in order>``.
    Saving or deleting a path rule bumps the paths generation, so every key
    built before the change becomes unreachable.
    """
    # Order matters: the first path is the full path, which wins a tie.
    raw = "\x00".join([str(site_id), language or "", *paths])
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{_prefix()}:pathrule:p{paths_generation()}:{digest}"


def path_rule_lookup(site_id, language, paths, compute):
    """Return the cached ``PathProvider`` result, or ``compute()`` it and cache it.

    ``compute`` returns a partial ``SeoMetadata`` or ``None`` (no rule); ``None``
    is stored as :data:`PATH_RULE_MISS`. With ``CACHE_TTL = 0`` this just calls
    ``compute()``.
    """
    if not cache_enabled():
        return compute()
    key = path_rule_key(site_id, language, paths)
    cached = _cache().get(key)
    if cached is not None:
        return None if cached == PATH_RULE_MISS else cached
    result = compute()
    _cache().set(key, PATH_RULE_MISS if result is None else result, get_settings()["CACHE_TTL"])
    return result


def cache_get(key: str):
    return _cache().get(key)


def cache_set(key: str, value) -> None:
    _cache().set(key, value, get_settings()["CACHE_TTL"])


# --- invalidation -------------------------------------------------------------


def invalidate(app_model: str, pk, using=None) -> None:
    """Bump the object's generation counter so all cached variants expire (runs on commit)."""
    gen_key = _generation_key(app_model, pk)
    _after_commit(lambda: _bump_counter(gen_key), using=using)


def invalidate_instance(instance, using=None) -> None:
    label = _model_label(instance)
    pk = getattr(instance, "pk", None)
    if label is None or pk is None:
        return
    invalidate(label, pk, using=using)


def connect_invalidation() -> None:
    """Wire model save/delete + the public invalidate signal to invalidation.

    Idempotent (dispatch_uid guards), so calling it from every ``ready()`` is fine.
    """
    from django.db.models.signals import post_delete, post_save

    from .signals import seo_cache_invalidate

    post_save.connect(_on_model_change, dispatch_uid="seo_suite_invalidate_post_save")
    post_delete.connect(_on_model_change, dispatch_uid="seo_suite_invalidate_post_delete")
    seo_cache_invalidate.connect(_on_invalidate_signal, dispatch_uid="seo_suite_invalidate_signal")


def _on_model_change(sender, instance, **kwargs):
    # Connected globally; cheap gate keeps non-SEO saves fast.
    if _is_invalidatable(instance):
        invalidate_instance(instance, using=kwargs.get("using"))


def _on_invalidate_signal(sender, instance=None, identity=None, **kwargs):
    if instance is not None:
        invalidate_instance(instance)
        return
    if identity:
        app_model, _, pk = identity.rpartition(":")
        if app_model and pk:
            invalidate(app_model, pk)


# --- override-row receivers ---------------------------------------------------


def connect_object_rule_invalidation(model) -> None:
    """Invalidate the target object whenever a row of ``model`` (an ``AbstractSeoObject``) changes.

    Called for the shipped ``SeoObject``; call it from your own ``AppConfig.ready()``
    for a concrete subclass of ``AbstractSeoObject``.
    """
    from django.db.models.signals import post_delete, post_save

    uid = f"seo_suite_object_rule_{model._meta.label_lower}"
    post_save.connect(_on_object_rule_change, sender=model, dispatch_uid=f"{uid}_save")
    post_delete.connect(_on_object_rule_change, sender=model, dispatch_uid=f"{uid}_delete")


def _on_object_rule_change(sender, instance, **kwargs):
    from django.contrib.contenttypes.models import ContentType

    try:
        ct = ContentType.objects.get_for_id(instance.content_type_id)
    except ContentType.DoesNotExist:
        return  # target model gone; nothing cached can match it any more
    invalidate(f"{ct.app_label}.{ct.model}", instance.object_id, using=kwargs.get("using"))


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


# --- robots.txt body cache ----------------------------------------------------
# Keyed per serving-site, but with a single global generation counter folded in.
# Any RobotsTxt change bumps the generation, so every site's cached body expires
# at once — important because a global (site_id IS NULL) version can be served
# under many sites, and we can't enumerate which site keys to drop.


def robots_cache_enabled() -> bool:
    return get_settings()["ROBOTS_CACHE_TTL"] > 0


def _robots_gen_key() -> str:
    return f"{_prefix()}:robots:gen"


def _robots_gen() -> int:
    return _read_counter(_robots_gen_key())


def robots_cache_key(site_id) -> str:
    # Holds the body only; ``Sitemap:`` lines are added per request by the view.
    # The ``body`` segment keeps 0.3.0 entries (which included those lines) from
    # being read after an upgrade.
    return f"{_prefix()}:robots:body:{site_id}:v{_robots_gen()}"


def get_robots(site_id):
    if not robots_cache_enabled():
        return None
    return _cache().get(robots_cache_key(site_id))


def set_robots(site_id, body: str) -> None:
    if not robots_cache_enabled():
        return
    _cache().set(robots_cache_key(site_id), body, get_settings()["ROBOTS_CACHE_TTL"])


def invalidate_robots(site_id=None, using=None) -> None:
    """Bump the global robots generation so every cached site body expires (runs on commit)."""
    _after_commit(lambda: _bump_counter(_robots_gen_key()), using=using)


def connect_robots_invalidation() -> None:
    """Bust the per-site robots cache whenever a RobotsTxt row changes."""
    from django.db.models.signals import post_delete, post_save

    from .models import RobotsTxt

    post_save.connect(_on_robots_change, sender=RobotsTxt, dispatch_uid="seo_suite_robots_post_save")
    post_delete.connect(_on_robots_change, sender=RobotsTxt, dispatch_uid="seo_suite_robots_post_delete")


def _on_robots_change(sender, instance, **kwargs):
    invalidate_robots(instance.site_id, using=kwargs.get("using"))
