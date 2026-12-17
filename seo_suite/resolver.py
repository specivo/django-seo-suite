"""The resolver: collect provider layers, merge by precedence, finalize, cache.

``BaseResolver`` defines the contract with small, individually-overridable
methods so a project or an extension package can subclass and change one step
via the ``SEO_SUITE['RESOLVER_CLASS']`` setting. ``Resolver`` is the shipped
default; it builds each precedence layer in its own ``get_*_layer`` method.
"""

from __future__ import annotations

import logging

from .conf import get_settings
from .guard import apply_indexing_guard
from .metadata import FinalizedSeoMetadata, SeoMetadata
from .providers import (
    PRECEDENCE_GLOBAL,
    PRECEDENCE_OBJECT,
    PRECEDENCE_SITE,
    PRECEDENCE_VIEW,
    Context,
)
from .providers.registry import provider_registry
from .signals import seo_metadata_resolved

logger = logging.getLogger("seo_suite")


def _dict_to_metadata(data) -> SeoMetadata | None:
    if not data:
        return None
    if isinstance(data, SeoMetadata):
        return data
    return SeoMetadata.partial(**data)


class BaseResolver:
    """Resolution pipeline: collect layers, merge, finalize, cache, signal.

    Override points:

    * ``collect_layers(context)`` - return the ``(priority, SeoMetadata)`` layers,
      sorted low -> high. ``Resolver`` implements it with the per-layer hooks
      ``get_global_layer``, ``get_site_layer``, ``get_provider_layers``,
      ``get_object_layer`` and ``get_view_layer``; override one of those to change
      a single layer.
    * ``finalize(merged, context)`` - turn the merged ``SeoMetadata`` into
      ``FinalizedSeoMetadata``.
    * ``build_canonicalizer(context)`` - the callable that absolutizes URLs.
    * ``dispatch_resolved(finalized, context)`` - send ``seo_metadata_resolved``.

    ``resolve`` applies the indexing guard (``seo_suite.guard.apply_indexing_guard``)
    after the cache step and again after the signal, and normalises ``robots``
    after the signal (``FinalizedSeoMetadata.normalise_robots``). A subclass that
    overrides ``resolve`` itself must do the same.
    """

    def resolve(self, context: Context) -> FinalizedSeoMetadata:
        finalized = self._cached_resolve(context)
        # The indexing guard runs after the cache step, so a forced noindex is
        # never stored where a production deployment sharing the cache could read it.
        apply_indexing_guard(finalized, context)
        # The signal fires on every resolve (cache hit or miss). It runs AFTER
        # caching, so per-request mutation by receivers never leaks into the
        # cached value (Django returns a fresh copy from cache.get).
        self.dispatch_resolved(finalized, context)
        # A receiver may have set ``robots`` to a dict, a RobotsDirectives or a raw string.
        finalized.normalise_robots()
        # Again, so a receiver that sets ``robots`` cannot undo the guard.
        apply_indexing_guard(finalized, context)
        return finalized

    def _cached_resolve(self, context: Context) -> FinalizedSeoMetadata:
        from .cache import cache_enabled, cache_get, cache_set, make_key

        if not cache_enabled() or not self.is_cacheable(context):
            return self.compute(context)
        key = make_key(context)
        if key is None:
            return self.compute(context)
        cached = cache_get(key)
        if cached is not None:
            # An entry written before robots values were normalised (0.4.0).
            cached.normalise_robots()
            return cached
        finalized = self.compute(context)
        cache_set(key, finalized)
        return finalized

    def is_cacheable(self, context: Context) -> bool:
        """``False`` when any registered provider declares ``cacheable = False``."""
        return all(getattr(provider, "cacheable", True) for provider in provider_registry.get_all())

    def compute(self, context: Context) -> FinalizedSeoMetadata:
        layers = self.collect_layers(context)
        merged = SeoMetadata.merge_all([md for _prio, md in layers])
        return self.finalize(merged, context)

    def collect_layers(self, context: Context) -> list[tuple[int, SeoMetadata]]:
        """Return ``(priority, metadata)`` pairs sorted low -> high (stable)."""
        raise NotImplementedError

    def finalize(self, merged: SeoMetadata, context: Context) -> FinalizedSeoMetadata:
        return merged.finalize(canonicalizer=self.build_canonicalizer(context))

    def build_canonicalizer(self, context: Context):
        return None

    def dispatch_resolved(self, finalized: FinalizedSeoMetadata, context: Context) -> None:
        """Send ``seo_metadata_resolved``; a raising receiver is logged, not propagated."""
        responses = seo_metadata_resolved.send_robust(sender=type(self), metadata=finalized, context=context)
        for receiver, result in responses:
            if isinstance(result, Exception):
                logger.error("seo_metadata_resolved receiver %r failed", receiver, exc_info=result)


class Resolver(BaseResolver):
    """Default resolver implementing the documented precedence ladder.

    ``collect_layers`` calls the five layer hooks below in this order and sorts
    the result by ``(priority, collection order)``, so layers of equal priority
    keep the order they were collected in. Each hook may be overridden on its own;
    returning ``None`` (or an empty list) drops that layer.
    """

    def collect_layers(self, context: Context) -> list[tuple[int, SeoMetadata]]:
        collected: list[tuple[int, SeoMetadata]] = []

        def add(priority: int, md: SeoMetadata | None) -> None:
            if md is not None:
                collected.append((priority, md))

        add(PRECEDENCE_GLOBAL, self.get_global_layer(context))
        add(PRECEDENCE_SITE, self.get_site_layer(context))
        for priority, md in self.get_provider_layers(context) or []:
            add(priority, md)
        add(PRECEDENCE_OBJECT, self.get_object_layer(context))
        add(PRECEDENCE_VIEW, self.get_view_layer(context))

        ordered = sorted(enumerate(collected), key=lambda item: (item[1][0], item[0]))
        return [layer for _seq, layer in ordered]

    # ---- layer hooks ---------------------------------------------------------
    def get_global_layer(self, context: Context) -> SeoMetadata | None:
        """Global defaults (priority ``PRECEDENCE_GLOBAL``).

        ``SEO_SUITE['DEFAULTS']`` merged with the JSON-LD built from
        ``SEO_SUITE['DEFAULT_SCHEMA_PROFILES']``. A default profile key that the
        context object (``SEO_SCHEMA_PROFILES``) or view (``seo_schema_profiles``)
        already lists is skipped, because that layer emits the block itself.
        """
        settings = get_settings()
        defaults = _dict_to_metadata(settings["DEFAULTS"])
        schema = self._build_default_schema(context, settings["DEFAULT_SCHEMA_PROFILES"])
        if not schema:
            return defaults
        schema_layer = SeoMetadata.partial(jsonld=schema)
        if defaults is None:
            return schema_layer
        return SeoMetadata.merge(defaults, schema_layer)

    @staticmethod
    def _build_default_schema(context: Context, keys) -> list[dict]:
        """JSON-LD for the default profile keys not already emitted by the object or view."""
        if not keys:
            return []
        already: set[str] = set()
        for source, attr in ((context.object, "SEO_SCHEMA_PROFILES"), (context.view, "seo_schema_profiles")):
            listed = getattr(source, attr, None) if source is not None else None
            if isinstance(listed, (list, tuple, set, frozenset)):
                already.update(listed)
        remaining = [key for key in keys if key not in already]
        if not remaining:
            return []
        from .schema import build_profiles

        return build_profiles(remaining, context.object, context)

    def get_site_layer(self, context: Context) -> SeoMetadata | None:
        """Per-site defaults from ``SEO_SUITE['SITE_DEFAULTS']`` (priority ``PRECEDENCE_SITE``).

        Uses the entry for ``context.site_id``, else the ``None`` entry.
        """
        site_defaults = get_settings()["SITE_DEFAULTS"]
        site_layer = site_defaults.get(context.site_id)
        if site_layer is None:
            site_layer = site_defaults.get(None)
        return _dict_to_metadata(site_layer)

    def get_provider_layers(self, context: Context) -> list[tuple[int, SeoMetadata]]:
        """One ``(provider.priority, metadata)`` pair per registered provider that answered.

        Providers run in ascending priority; a provider that raises is logged and skipped.
        """
        layers: list[tuple[int, SeoMetadata]] = []
        for provider in provider_registry.get_all():
            md = self._safe_provide(provider, context)
            if md is not None:
                layers.append((provider.priority, md))
        return layers

    def get_object_layer(self, context: Context) -> SeoMetadata | None:
        """``context.object.get_seo_metadata(context)`` (priority ``PRECEDENCE_OBJECT``)."""
        obj = context.object
        if obj is None or not hasattr(obj, "get_seo_metadata"):
            return None
        return self._safe_object(obj, context)

    def get_view_layer(self, context: Context) -> SeoMetadata | None:
        """``context.view.get_seo_metadata(context)`` (priority ``PRECEDENCE_VIEW``)."""
        view = context.view
        if view is None or not hasattr(view, "get_seo_metadata"):
            return None
        return self._safe_object(view, context)

    def build_canonicalizer(self, context: Context):
        from .canonical import make_canonicalizer

        return make_canonicalizer(context)

    # ---- defensive provider invocation --------------------------------------
    def _safe_provide(self, provider, context) -> SeoMetadata | None:
        try:
            return provider.provide(context)
        except Exception:  # noqa: BLE001 - a bad provider must not break the page
            logger.exception("SEO provider %r failed", provider)
            return None

    def _safe_object(self, obj, context) -> SeoMetadata | None:
        try:
            return obj.get_seo_metadata(context)
        except Exception:  # noqa: BLE001
            logger.exception("get_seo_metadata on %r failed", obj)
            return None


_resolver_instance = None


def get_resolver() -> BaseResolver:
    """Instantiate (once) the resolver named by ``SEO_SUITE['RESOLVER_CLASS']``."""
    global _resolver_instance
    settings = get_settings()
    cls = settings["RESOLVER_CLASS"]
    # Exact type, not isinstance: switching from a subclass back to its base
    # class must rebuild the instance.
    if _resolver_instance is None or type(_resolver_instance) is not cls:
        _resolver_instance = cls()
    return _resolver_instance


def reset_resolver() -> None:
    """Drop the cached resolver instance (used after settings change / in tests)."""
    global _resolver_instance
    _resolver_instance = None
