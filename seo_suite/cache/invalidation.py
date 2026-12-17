"""Invalidation of the resolution cache: what a change makes stale, and the receivers that bump it.

A per-object generation counter is bumped on save/delete, so a single ``incr``
expires every site/language/view/host variant at once. With multi-table
inheritance a change also bumps the counters of the instance's parents and of
the children that share its primary key. Bumps run after the surrounding
transaction commits (``transaction.on_commit``).

The ``post_save``/``post_delete`` receivers are connected per model, never
globally, so Django's fast deletes keep working for every other model.
"""

from __future__ import annotations

from ..conf import get_settings
from .backend import _after_commit, _bump_counters, logger
from .identity import (
    _allowed_labels,
    _ancestor_identities,
    _concrete_label,
    _is_cached_model,
    _model_label,
    _with_pk_descendants,
)
from .resolution import _generation_key

# Both are rebound, never mutated, so a thread reading one never sees it half-built.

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


# --- what a change makes stale ----------------------------------------------------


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


# --- model receivers --------------------------------------------------------------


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

    from ..signals import seo_cache_invalidate

    seo_cache_invalidate.connect(_on_invalidate_signal, dispatch_uid="seo_suite_invalidate_signal")
    class_prepared.connect(_on_class_prepared, dispatch_uid="seo_suite_invalidate_class_prepared")
    setting_changed.connect(_on_setting_changed, dispatch_uid="seo_suite_invalidate_setting_changed")
    _sync_model_receivers()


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
