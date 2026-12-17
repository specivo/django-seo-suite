"""What may be cached: model labels, the ``OBJECT_MODELS`` allowlist and object identities.

Labels are always the *concrete* model's lower-cased label, so a proxy and its
concrete model share keys and counters. The multi-table helpers here read
forward fields only; the maps they build live in :mod:`.invalidation`.
"""

from __future__ import annotations

from ..conf import get_settings
from ..providers import Context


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
    from ..providers.model_mixin import SeoModelMixin

    if isinstance(obj, SeoModelMixin):
        return True
    label = _model_label(obj)
    return label is not None and label in _allowed_labels()


def _is_cached_model(model, allowed: set[str]) -> bool:
    """Instances of ``model`` can be cached: a ``SeoModelMixin`` subclass or allowlisted by concrete model."""
    from ..providers.model_mixin import SeoModelMixin

    return issubclass(model, SeoModelMixin) or _model_label(model) in allowed


def object_identity(context: Context) -> tuple[str, object] | None:
    obj = context.object
    if obj is None:
        return None
    pk = getattr(obj, "pk", None)
    label = _model_label(obj)
    if pk is None or label is None:
        return None
    return (label, pk)


# --- multi-table inheritance ----------------------------------------------------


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
