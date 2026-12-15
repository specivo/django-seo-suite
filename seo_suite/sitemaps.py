"""``SeoSitemap``: a ``django.contrib.sitemaps.Sitemap`` base driven by the resolver.

For each item the sitemap runs the same resolver as the page (global, site,
``SeoPath``, ``SeoObject``, extension providers and the object's own
``get_seo_metadata``), with no request and no view. What is guaranteed:

* ``<loc>`` is the resolved canonical's path and query, served on the sitemap's
  domain. When no canonical resolves, Django's default (``get_absolute_url``)
  is used.
* A canonical on another host than the sitemap's domain is not moved onto this
  domain: the item falls back to Django's default location.
* With ``exclude_noindex = True`` (the default), items whose resolved ``robots``
  contains ``noindex`` (or ``none``) are left out.
* Only the canonical and ``robots`` are needed, so the resolution runs without
  the cache, without the ``seo_metadata_resolved`` signal and without building
  JSON-LD (``Context.extra["skip_schema"]``).
* While the indexing guard is active for the sitemap's domain
  (``SEO_SUITE["INDEXING_GUARD"]``), ``get_urls`` returns no URLs.

The view layer (``SeoViewMixin``) is not part of a sitemap resolution, because
there is no view: a canonical set only on a view cannot reach ``<loc>``.

Hreflang is delegated to Django's built-in sitemap support. Set ``i18n``,
``alternates`` and ``x_default`` on your subclass::

    class ArticleSitemap(SeoSitemap):
        i18n = True
        alternates = True
        x_default = True
        def items(self):
            return Article.objects.filter(published=True)
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from django.contrib.sitemaps import Sitemap
from django.utils import translation

from .guard import indexing_blocked

logger = logging.getLogger("seo_suite")

_LASTMOD_FIELDS = ("updated_at", "modified", "date_modified", "updated", "last_modified")
_NOINDEX_TOKENS = {"noindex", "none"}


def _is_noindex(robots) -> bool:
    if not isinstance(robots, str) or not robots:
        return False
    tokens = {token.strip().lower() for token in robots.split(",")}
    return bool(tokens & _NOINDEX_TOKENS)


class SeoSitemap(Sitemap):
    """Sitemap whose ``location`` is the object's resolved SEO canonical."""

    #: Leave out items whose resolved ``robots`` contains ``noindex``.
    exclude_noindex = True

    _seo_resolved: dict | None = None
    _seo_domain: str | None = None
    _seo_site_id: int | None = None

    # -- Django hooks ---------------------------------------------------------
    def get_urls(self, page=1, site=None, protocol=None):
        # Resolve each item once per call: ``_items`` (noindex filter) and
        # ``location`` share this dict, keyed by item and language.
        domain = self.get_domain(site)
        if indexing_blocked(host=domain):
            # Non-production deployment: list nothing (see seo_suite.guard).
            return []
        self._seo_resolved = {}
        self._seo_domain = domain
        self._seo_site_id = self.get_seo_site_id(site)
        try:
            return super().get_urls(page=page, site=site, protocol=protocol)
        finally:
            self._seo_resolved = None
            self._seo_domain = None
            self._seo_site_id = None

    def get_seo_site_id(self, site):
        """The site id the items are resolved for, from the ``site`` Django passes to ``get_urls``.

        A ``django.contrib.sites`` ``Site`` gives its ``id``. Without one (a ``RequestSite``,
        or no site at all) this falls back to ``get_current_site_id(None)``. Override it when
        ``SEO_SUITE["SITE_ID_RESOLVER"]`` numbers sites differently from ``django.contrib.sites``.
        """
        site_id = getattr(site, "id", None)
        if isinstance(site_id, int) and not isinstance(site_id, bool):
            return site_id
        from .sites import get_current_site_id

        return get_current_site_id(None)

    def _items(self):
        if indexing_blocked(host=self._seo_domain):
            # Also reached by the sitemap index (paginator), outside get_urls: no
            # item is resolved on a guarded deployment.
            return []
        items = super()._items()
        if not self.exclude_noindex:
            return items
        kept = []
        for entry in items:
            if self.i18n:
                item, lang_code = entry
                with translation.override(lang_code):
                    metadata = self._seo_resolve(item)
            else:
                metadata = self._seo_resolve(entry)
            if metadata is not None and _is_noindex(metadata.robots):
                continue
            kept.append(entry)
        return kept

    def location(self, item):
        canonical = self._seo_canonical(item)
        if canonical:
            parts = urlsplit(canonical)
            if parts.netloc and self._seo_domain and parts.netloc.lower() != self._seo_domain.lower():
                # A cross-domain canonical: don't rewrite it onto this domain.
                return super().location(item)
            path = parts.path or "/"
            return f"{path}?{parts.query}" if parts.query else path
        return super().location(item)

    def lastmod(self, item):
        for attr in _LASTMOD_FIELDS:
            value = getattr(item, attr, None)
            if value:
                return value
        return None

    # -- resolution -----------------------------------------------------------
    def _seo_canonical(self, item):
        metadata = self._seo_resolve(item)
        if metadata is None:
            return None
        return metadata.canonical_url or None

    def _seo_resolve(self, item):
        """Resolve ``item`` through the resolver (no cache, no signal, no JSON-LD)."""
        language = translation.get_language()
        cache = self._seo_resolved
        key = None
        if cache is not None:
            key = (self._seo_item_key(item), language)
            hit = cache.get(key)
            # The item is kept alongside the result so an ``id()`` key can't be
            # reused by another object during the call.
            if hit is not None and (key[0][0] != "id" or hit[0] is item):
                return hit[1]
        site_id = self._seo_site_id if cache is not None else self.get_seo_site_id(None)
        metadata = self._seo_compute(item, language, site_id)
        if cache is not None:
            cache[key] = (item, metadata)
        return metadata

    @staticmethod
    def _seo_item_key(item):
        meta = getattr(item, "_meta", None)
        pk = getattr(item, "pk", None)
        if meta is not None and pk is not None:
            return (meta.label_lower, pk)
        return ("id", id(item))

    @staticmethod
    def _seo_compute(item, language, site_id):
        from .providers import Context
        from .resolver import get_resolver

        path = None
        if hasattr(item, "get_absolute_url"):
            try:
                path = item.get_absolute_url()
            except Exception:  # noqa: BLE001 - the default location will raise if it matters
                path = None
        context = Context(
            object=item,
            path=path,
            site_id=site_id,
            language=language,
            extra={"skip_schema": True},
        )
        try:
            return get_resolver().compute(context)
        except Exception:  # noqa: BLE001 - a bad item must not break the sitemap
            logger.exception("SEO resolution for sitemap item %r failed", item)
            return None
