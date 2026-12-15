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
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time

from django.core.cache import caches
from django.db import transaction

from .conf import get_settings
from .providers import Context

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


# --- what may be cached -------------------------------------------------------


def _model_label(obj) -> str | None:
    """Lower-cased label of the concrete model behind ``obj`` (a model or an instance).

    A proxy shares its concrete model's label, so both use the same keys and counters.
    """
    meta = getattr(obj, "_meta", None)
    if meta is None:
        return None
    return meta.concrete_model._meta.label_lower


def _concrete_label(label: str) -> str:
    """Label of the concrete model that ``label`` names; ``label`` (lower-cased) when no installed model has it."""
    from django.apps import apps
    from django.core.exceptions import AppRegistryNotReady

    label = label.lower()
    try:
        model = apps.get_model(label, require_ready=False)
    except (AppRegistryNotReady, LookupError, ValueError):
        return label
    return model._meta.concrete_model._meta.label_lower


_allowed_memo: tuple[frozenset[str], frozenset[str]] = (frozenset(), frozenset())


def _allowed_labels() -> frozenset[str]:
    """Concrete-model labels of ``OBJECT_MODELS``: listing a proxy allows its concrete model and the reverse.

    Memoised on the raw entries, so the request path does no registry lookups
    while the setting is unchanged.
    """
    global _allowed_memo
    raw = frozenset(_allowlist())
    memo_raw, memo_labels = _allowed_memo
    if raw == memo_raw:
        return memo_labels
    labels = frozenset(_concrete_label(item) for item in raw)
    if _apps_ready():  # before that a proxy entry may not resolve yet; do not keep the result
        _allowed_memo = (raw, labels)
    return labels


def _apps_ready() -> bool:
    from django.apps import apps

    return apps.models_ready


def is_allowlisted(label: str) -> bool:
    """``True`` when the model ``app_label.model_name`` names is in ``SEO_SUITE['OBJECT_MODELS']``.

    Compared case-insensitively and by concrete model, so a proxy and its
    concrete model are allowlisted together.
    """
    return _concrete_label(label) in _allowed_labels()


def _is_invalidatable(obj) -> bool:
    from .providers.model_mixin import SeoModelMixin

    if isinstance(obj, SeoModelMixin):
        return True
    label = _model_label(obj)
    return label is not None and label in _allowed_labels()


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


# --- invalidation -------------------------------------------------------------


def _invalidate_identities(own, related=(), using=None) -> None:
    """Bump the counters of ``(label, pk)`` pairs in one callback on commit.

    ``own`` counters are created when missing; ``related`` ones (multi-table
    parents and children) are only incremented when they exist.
    """
    keys = [_generation_key(label, pk) for label, pk in own]
    related_keys = [_generation_key(label, pk) for label, pk in related]
    if keys or related_keys:
        _after_commit(lambda: _bump_counters(keys, related_keys), using=using)


def invalidate(app_model: str, pk, using=None) -> None:
    """Bump the object's generation counter so all cached variants expire (runs on commit).

    ``app_model`` may name a proxy: the counter is its concrete model's.
    """
    _invalidate_identities([(_concrete_label(app_model), pk)], using=using)


def invalidate_instance(instance, using=None) -> None:
    """Expire every cached resolution of ``instance`` (runs on commit).

    With multi-table inheritance this also expires the instance's parents and
    the children that share its primary key, where those can be cached.
    """
    if getattr(instance, "_meta", None) is None or getattr(instance, "pk", None) is None:
        return
    own, *related = _invalidation_identities(instance)
    _invalidate_identities([own], [i for i in related if i[0] in _cached_labels], using=using)


# --- proxies and multi-table inheritance ----------------------------------------


def _ancestor_identities(instance, meta):
    """``(label, pk)`` of each concrete ancestor, read from the instance's parent links.

    The link is read per parent because a model with two concrete parents has a
    different primary key value in the second one.
    """
    for parent, link in meta.parents.items():
        if link is not None:
            pk = getattr(instance, link.attname, None)
            if pk is not None:
                yield parent._meta.label_lower, pk
        yield from _ancestor_identities(instance, parent._meta)


def _pk_parent_chain(model):
    """Labels of the ancestors reached by following primary keys that are parent links.

    A child whose primary key is its link to a parent has the same primary key
    value as that parent row (and, along the chain, as each further ancestor).
    Forward fields only: reverse relations must not be read before the app
    registry is fully ready, or Django keeps an incomplete relation tree.
    """
    pk = model._meta.concrete_model._meta.pk
    while pk is not None and pk.remote_field is not None and pk.remote_field.parent_link:
        parent = pk.remote_field.model
        if isinstance(parent, str):  # not resolved yet
            return
        parent_meta = parent._meta.concrete_model._meta
        yield parent_meta.label_lower
        pk = parent_meta.pk


def _with_pk_descendants(children: dict[str, frozenset[str]], models) -> dict[str, frozenset[str]]:
    """``children`` plus each concrete model in ``models`` under every ancestor of its pk chain."""
    result = dict(children)
    for model in models:
        if model._meta.proxy:
            continue
        label = model._meta.label_lower
        for ancestor in _pk_parent_chain(model):
            result[ancestor] = result.get(ancestor, frozenset()) | {label}
    return result


def _invalidation_identities(instance) -> list[tuple[str, object]]:
    """Every cached identity a change to ``instance`` can make stale, its own first.

    Its own (by concrete model), its multi-table ancestors' and those of the
    children that share its primary key.
    """
    meta = instance._meta.concrete_model._meta
    pk = instance.pk
    found = {meta.label_lower: pk}
    for label, parent_pk in _ancestor_identities(instance, meta):
        found.setdefault(label, parent_pk)
    for label in sorted(_pk_children.get(meta.label_lower, ())):
        found.setdefault(label, pk)
    return list(found.items())


def _lineage_labels(model):
    """Labels of the concrete model behind ``model``, its ancestors and its pk-sharing descendants."""
    meta = model._meta.concrete_model._meta
    yield meta.label_lower
    for parent in meta.get_parent_list():
        yield parent._meta.label_lower
    yield from _pk_children.get(meta.label_lower, ())


# Both sets are rebound, never mutated, so a thread reading one never sees it half-built.

#: Concrete-model labels whose instances (or their proxies' instances) can be cached.
#: Rebuilt by :func:`_sync_model_receivers`; filters what a save invalidates.
_cached_labels: frozenset[str] = frozenset()

#: Concrete-model label -> labels of the multi-table descendants that share its primary key.
_pk_children: dict[str, frozenset[str]] = {}

#: Models whose ``post_save``/``post_delete`` go to :func:`_on_model_change`.
#: A plain set on purpose: the dispatcher keeps only ``id(sender)``, so holding the
#: class keeps its id from being reused by a new class while the receiver is connected.
_connected_models: set[type] = set()
_SAVE_UID = "seo_suite_invalidate_post_save"
_DELETE_UID = "seo_suite_invalidate_post_delete"


def connect_invalidation() -> None:
    """Wire model save/delete + the public invalidate signal to invalidation.

    The save and delete receivers are connected per model, only for models that
    can carry SEO metadata (:func:`_wants_receivers`). A receiver without a
    sender would listen for every model, and Django then refuses to delete any
    queryset with one statement (``Collector.can_fast_delete``).

    Models created later are connected on ``class_prepared``; a change of
    ``SEO_SUITE`` (``override_settings``) reconciles the allowlisted models.
    Idempotent (dispatch_uid guards), so calling it again is fine.
    """
    from django.core.signals import setting_changed
    from django.db.models.signals import class_prepared

    from .signals import seo_cache_invalidate

    seo_cache_invalidate.connect(_on_invalidate_signal, dispatch_uid="seo_suite_invalidate_signal")
    class_prepared.connect(_on_class_prepared, dispatch_uid="seo_suite_invalidate_class_prepared")
    setting_changed.connect(_on_setting_changed, dispatch_uid="seo_suite_invalidate_setting_changed")
    _sync_model_receivers()


def _allowlist() -> set[str]:
    """Lower-cased ``OBJECT_MODELS`` labels.

    A bad value never raises (check E004 reports it): a plain string is one
    entry, a non-iterable value is ignored, entries that are not strings are skipped.
    """
    allow = get_settings()["OBJECT_MODELS"] or []
    if isinstance(allow, str):
        allow = [allow]
    try:
        return {item.lower() for item in allow if isinstance(item, str)}
    except TypeError:
        return set()


def _is_cached_model(model, allowed: set[str]) -> bool:
    """Instances of ``model`` can be cached: a ``SeoModelMixin`` subclass or allowlisted by concrete model."""
    from .providers.model_mixin import SeoModelMixin

    return issubclass(model, SeoModelMixin) or _model_label(model) in allowed


def _wants_receivers(model, cached: set[str]) -> bool:
    """``True`` when a save or delete through ``model`` can make a cached entry stale.

    That is when its concrete model, a multi-table ancestor or a child sharing
    its primary key has a label in ``cached``. Proxies count through their
    concrete model, so a proxy of a cached model and the concrete model behind
    a cached proxy both get the receivers: the dispatcher matches the exact sender.
    """
    return any(label in cached for label in _lineage_labels(model))


def _connect_model(model) -> None:
    from django.db.models.signals import post_delete, post_save

    # The dispatcher keys a receiver by (dispatch_uid, id(sender)), so one uid serves every model.
    post_save.connect(_on_model_change, sender=model, dispatch_uid=_SAVE_UID)
    post_delete.connect(_on_model_change, sender=model, dispatch_uid=_DELETE_UID)
    _connected_models.add(model)


def _disconnect_model(model) -> None:
    from django.db.models.signals import post_delete, post_save

    post_save.disconnect(sender=model, dispatch_uid=_SAVE_UID)
    post_delete.disconnect(sender=model, dispatch_uid=_DELETE_UID)
    _connected_models.discard(model)


def _sync_model_receivers() -> None:
    """Connect the receivers for every installed model that wants them; drop them from the rest.

    Called by :func:`connect_invalidation` and whenever ``SEO_SUITE`` changes.
    Models outside the app registry (connected on ``class_prepared``) keep their
    receivers while they still want them.
    """
    global _cached_labels, _pk_children
    from django.apps import apps

    if not apps.models_ready:
        return  # ready() calls this again once every model is loaded
    allowed = _allowed_labels()
    candidates = set(apps.get_models()) | _connected_models
    _pk_children = _with_pk_descendants({}, candidates)
    _cached_labels = frozenset(_model_label(model) for model in candidates if _is_cached_model(model, allowed))
    for model in candidates:
        if _wants_receivers(model, _cached_labels):
            _connect_model(model)
        elif model in _connected_models:
            _disconnect_model(model)


def _is_migration_state_model(model) -> bool:
    """Historical models rendered by migrations: holding them would keep each migration state alive.

    A data migration that saves through them does not invalidate; the cache keys
    carry the same labels, so send ``seo_cache_invalidate`` there if needed.
    """
    from django.db.migrations.state import StateApps

    return isinstance(model._meta.apps, StateApps)


def _on_class_prepared(sender, **kwargs):
    global _cached_labels, _pk_children
    try:
        if _is_migration_state_model(sender):
            return
        _pk_children = _with_pk_descendants(_pk_children, [sender])
        if _is_cached_model(sender, _allowed_labels()):
            _cached_labels = _cached_labels | {_model_label(sender)}
        # A cached proxy or child also needs the receivers on its concrete model and parents.
        concrete = sender._meta.concrete_model
        for model in {sender, concrete, *concrete._meta.get_parent_list()}:
            if _wants_receivers(model, _cached_labels):
                _connect_model(model)
    except Exception:  # a bad setting must not break model loading
        logger.exception("seo_suite: could not connect cache invalidation for %r", sender)


def _on_setting_changed(*, setting=None, **kwargs):
    if setting != "SEO_SUITE":
        return
    get_settings().reload()  # do not depend on conf's receiver running first
    try:
        _sync_model_receivers()
    except Exception:  # a bad setting must not break override_settings
        logger.exception("seo_suite: could not reconnect cache invalidation receivers")


def _on_model_change(sender, instance, **kwargs):
    # Connected only for models related to a cached one; the filter keeps a plain
    # parent's own counter untouched and covers an allowlist entry removed while
    # a receiver was still connected.
    try:
        if getattr(instance, "pk", None) is None:
            return
        own, *related = _invalidation_identities(instance)
        _invalidate_identities(
            [own] if own[0] in _cached_labels else [],
            [i for i in related if i[0] in _cached_labels],
            using=kwargs.get("using"),
        )
    except Exception:  # noqa: BLE001 - a cache invalidation bug must not fail the save
        logger.exception("seo_suite: could not invalidate cached metadata for %r", instance)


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


def robots_body(site_id, compute) -> str:
    """The robots.txt body for ``site_id``: cached, or ``compute()`` it and cache it.

    The key is built once, before ``compute`` reads the database, so a version
    activated in between cannot leave the old body cached under the new
    generation. With ``ROBOTS_CACHE_TTL = 0`` this just calls ``compute()``; so
    does a cache error, which is logged.
    """
    if not robots_cache_enabled():
        return compute()
    key = _robots_key_or_none(site_id)
    if key is None:
        return compute()
    body = _safe_get(key, "reading the cached robots.txt body")
    if body is None:
        body = compute()
        _safe_set(key, body, get_settings()["ROBOTS_CACHE_TTL"], "storing the robots.txt body")
    return body


def _robots_key_or_none(site_id) -> str | None:
    """:func:`robots_cache_key`, or ``None`` when the generation cannot be read (logged)."""
    try:
        return robots_cache_key(site_id)
    except Exception:  # noqa: BLE001 - a down cache must not break robots.txt
        _log_cache_error("reading the robots.txt generation")
        return None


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


# --- redirect rules (seo_suite.contrib.redirects) -----------------------------
# One generation counter for every redirect rule. Lookup results are cached under
# keys that carry it, so bumping it expires them all. Bulk writes (import,
# flatten) send no signals and call invalidate_redirects() once themselves.
# Without a cache the counter lives in this process only: it still tells the
# in-process regex memo that a rule changed here.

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
