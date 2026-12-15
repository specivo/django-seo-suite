"""Caching of rendered sitemap pages (``SEO_SUITE["SITEMAP_CACHE_TTL"]``).

With a TTL above 0 the package's views store each rendered page and the index,
and the index stores each section's page boundaries for the page views. The key
holds the section, the page, the site, the protocol, the domain and the active
language (a section without ``i18n`` resolves under it), and two
generation counters:

* ``sitemap``: bumped (after commit) when a row of a section's model, a
  ``SeoPath`` or a ``SeoObject`` is saved or deleted. The receivers are
  connected with ``sender=``, only for those models and only while the TTL is
  above 0, so other saves pay nothing.
* ``paths``: the resolution cache's path-rule counter (``cache.paths_generation``).

Counters follow ``seo_suite.cache`` (never expire, seeded with the time). A cache
error is logged and the page is rendered uncached. With ``LocMemCache`` each
process has its own counters, so other processes see a change when the TTL ends.
"""

from __future__ import annotations

import hashlib
import logging
import math

from django.utils import translation

from ..cache import (
    _after_commit,
    _bump_counter,
    _log_cache_error,
    _prefix,
    _read_counter,
    _safe_get,
    _safe_set,
    paths_generation,
)
from ..conf import get_settings

logger = logging.getLogger("seo_suite")


def cache_ttl() -> int:
    """``SITEMAP_CACHE_TTL`` in whole seconds (rounded up); 0 for a value that is not a positive number (``E042``)."""
    value = get_settings().get("SITEMAP_CACHE_TTL", 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return 0
    return math.ceil(value)


def _generation_key() -> str:
    return f"{_prefix()}:gen:sitemap"


def _digest(*parts) -> str:
    raw = "\x00".join(str(part) for part in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def generations() -> str | None:
    """The current generation counters, or ``None`` when the cache is down.

    Read once before rendering, so a change during the render cannot store old
    content under the new generation.
    """
    try:
        return f"g{_read_counter(_generation_key())}:p{paths_generation()}"
    except Exception:  # noqa: BLE001 - a down cache must not break the sitemap
        _log_cache_error("reading the sitemap generation")
        return None


def page_key(section: str, page, scope: tuple, gens: str | None) -> str | None:
    """Key of a rendered page (``section="_index"`` for the index); ``None`` without ``gens``.

    ``scope`` is ``(site_id, protocol, domain)``; the active language is added.
    """
    if gens is None:
        return None
    digest = _digest(*scope, translation.get_language())
    return f"{_prefix()}:sitemap:{section}:{page}:{gens}:{digest}"


def bounds_key(section: str, site_id, domain: str, gens: str | None, variant: str = "") -> str | None:
    """Key of a section's page boundaries (written by the index, read by the pages).

    ``variant`` is ``"hidden"`` for hidden sitemaps, so their keys never equal a public one.
    """
    if gens is None:
        return None
    digest = _digest(site_id, domain, translation.get_language(), variant)
    return f"{_prefix()}:sitemap-bounds:{section}:{gens}:{digest}"


def get(key: str | None):
    return None if key is None else _safe_get(key, "reading a cached sitemap")


def put(key: str | None, value) -> None:
    if key is not None:
        _safe_set(key, value, cache_ttl(), "storing a sitemap")


def invalidate_sitemaps(using=None) -> None:
    """Expire every cached sitemap page and index (runs on commit)."""
    _after_commit(lambda: _bump_counter(_generation_key()), using=using)


# --- receivers ------------------------------------------------------------------

_UID = "seo_suite_sitemap_invalidate"
_connected: set[type] = set()


def _on_change(sender, **kwargs):
    try:
        invalidate_sitemaps(using=kwargs.get("using"))
    except Exception:  # noqa: BLE001 - invalidation must never fail the save
        logger.exception("seo_suite: could not invalidate cached sitemaps")


def _rule_models() -> list[type]:
    from django.apps import apps

    models = []
    for app, label, name in (
        ("seo_suite.contrib.seopath", "seo_suite_seopath", "SeoPath"),
        ("seo_suite.contrib.seoobject", "seo_suite_seoobject", "SeoObject"),
    ):
        if apps.is_installed(app):
            models.append(apps.get_model(label, name))
    return models


def _models_of(name, sitemap) -> list:
    """``sitemap.cache_models``, else the model of ``items()`` (a queryset is built, not run)."""
    declared = getattr(sitemap, "cache_models", None)
    if declared is not None:
        return list(declared)
    try:
        model = getattr(sitemap.items(), "model", None)
    except Exception:  # noqa: BLE001 - e.g. items() queries a table that does not exist yet
        logger.warning(
            "seo_suite: sitemap section %r: items() failed; set cache_models so its changes expire the cache", name
        )
        return []
    return [] if model is None else [model]


def _section_models() -> list[type]:
    """The models behind the sections (with their concrete model and parents)."""
    from django.apps import apps

    from .discovery import get_sitemaps

    models: list[type] = []
    for name, sitemap in get_sitemaps(include_hidden=True).items():
        for model in _models_of(name, sitemap):
            if isinstance(model, str):
                model = apps.get_model(model)
            concrete = model._meta.concrete_model
            models.extend({model, concrete, *concrete._meta.get_parent_list()})
    return models


def wanted_models() -> set[type]:
    """Models whose saves and deletes expire cached sitemaps (none while the TTL is 0)."""
    if not cache_ttl():
        return set()
    return set(_rule_models()) | set(_section_models())


def sync_receivers() -> None:
    """Connect the receivers for :func:`wanted_models` and drop them from every other model."""
    from django.db.models.signals import post_delete, post_save

    wanted = wanted_models()
    for model in _connected - wanted:
        post_save.disconnect(sender=model, dispatch_uid=f"{_UID}_save")
        post_delete.disconnect(sender=model, dispatch_uid=f"{_UID}_delete")
    for model in wanted - _connected:
        post_save.connect(_on_change, sender=model, dispatch_uid=f"{_UID}_save")
        post_delete.connect(_on_change, sender=model, dispatch_uid=f"{_UID}_delete")
    _connected.clear()
    _connected.update(wanted)


def connected_models() -> frozenset[type]:
    return frozenset(_connected)


def _on_setting_changed(*, setting=None, **kwargs):
    if setting != "SEO_SUITE":
        return
    get_settings().reload()
    try:
        sync_receivers()
    except Exception:  # noqa: BLE001 - a bad setting must not break override_settings
        logger.exception("seo_suite: could not reconnect the sitemap cache receivers")


def connect_sitemap_invalidation() -> None:
    """Called from ``AppConfig.ready()``; idempotent."""
    from django.core.signals import setting_changed

    setting_changed.connect(_on_setting_changed, dispatch_uid=f"{_UID}_setting_changed")
    try:
        sync_receivers()
    except Exception:  # noqa: BLE001 - a bad setting must not break startup
        logger.exception("seo_suite: could not connect the sitemap cache receivers")
