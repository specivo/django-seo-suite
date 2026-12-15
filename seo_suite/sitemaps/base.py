"""``SeoSitemap``: a ``django.contrib.sitemaps.Sitemap`` base driven by the resolver.

For each item of a page the sitemap runs the same resolver as the page (global,
site, ``SeoPath``, ``SeoObject``, extension providers and the object's own
``get_seo_metadata``), with no request and no view. What is guaranteed:

* ``<loc>`` is the resolved canonical's path and query, served on the sitemap's
  domain. When no canonical resolves, Django's default (``get_absolute_url``)
  is used.
* Items are left out, in this order (:class:`Exclusion`): ``include_item(item)``
  is false; the item's ``get_absolute_url()`` (before resolution; items without
  one are not matched) matches ``SEO_SUITE["SITEMAP_EXCLUDE"]``; the resolved
  ``robots`` says ``noindex`` (``exclude_noindex``); the canonical is on another
  host than the sitemap's domain (``exclude_cross_host_canonical``, off by
  default). With ``location_cleanup`` a ``<loc>`` is listed once per page.
* Pages are cut from the raw ``items()``; the filters run per page, so a page
  may list fewer than ``limit`` URLs. Before resolving, every provider's
  ``prefetch`` reads the page's rules in a few batched queries.
* The state of one ``get_urls`` call (domain, site, resolved items) lives in a
  context variable, not on the instance, so concurrent calls on a shared
  instance list the right URLs. Django's own views still read
  ``latest_lastmod`` from the instance afterwards (their ``Last-Modified``);
  the package's views use a new instance per request.
* ``lastmod`` comes from ``lastmod_field``. With ``lastmod_cleanup`` future
  values are dropped; off (the default) they are written as returned, as in
  0.4.0. ``get_latest_lastmod()`` is one ``MAX()`` query for a model field.
* Defaults keep an upgrade from 0.4.0 quiet: ``limit`` is Django's 50,000
  (``SEO_SUITE["SITEMAP_PAGE_SIZE"]`` changes it), ``image_fields`` is empty,
  ``exclude_cross_host_canonical``, ``lastmod_cleanup`` and ``location_cleanup``
  are off, and a queryset with ``Meta.ordering`` keeps that order.
* The resolution runs without the cache, without the ``seo_metadata_resolved``
  signal and without building JSON-LD (``Context.extra["skip_schema"]``).
* While the indexing guard is active for the sitemap's domain
  (``SEO_SUITE["INDEXING_GUARD"]``), ``get_urls`` returns no URLs.

The view layer (``SeoViewMixin``) is not part of a sitemap resolution, because
there is no view: a canonical set only on a view cannot reach ``<loc>``.

Hreflang uses Django's ``i18n``, ``alternates`` and ``x_default`` options::

    class ArticleSitemap(SeoSitemap):
        i18n = True
        alternates = True
        x_default = True
        def items(self):
            return Article.objects.filter(published=True)
"""

from __future__ import annotations

import enum
import logging
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings as django_settings
from django.contrib.sitemaps import Sitemap
from django.core.exceptions import FieldDoesNotExist
from django.core.paginator import Paginator
from django.db.models import QuerySet, prefetch_related_objects
from django.db.models.fields.files import FieldFile
from django.utils import translation
from django.utils.encoding import iri_to_uri

from ..guard import indexing_blocked
from ..robots import is_noindex
from .entries import SitemapImage, collect_images, is_signed_url
from .exclude import exclude_patterns, is_excluded
from .lastmod import LASTMOD_FIELD_NAMES, clean_lastmod, default_lastmod_field, latest, latest_in_queryset
from .paging import SectionPages, keyset_source, page_rows, scan_pages
from .videos import collect_videos

logger = logging.getLogger("seo_suite")


class _Auto:
    """``lastmod_field`` default: pick the field from the model of ``items()``."""

    def __repr__(self) -> str:
        return "AUTO"


#: ``lastmod_field`` default (public: a subclass can set it back to the default).
AUTO = _Auto()


class Exclusion(enum.Enum):
    """Why a URL candidate of a page is not listed, in the order the rules run."""

    INCLUDE_ITEM = "include_item"
    SITEMAP_EXCLUDE = "sitemap_exclude"
    NOINDEX = "noindex"
    CROSS_HOST_CANONICAL = "cross_host_canonical"


@dataclass
class _Entry:
    """One URL candidate of a page: the item, its language (``i18n``) and its path."""

    item: Any
    lang: str | None
    path: str | None
    metadata: Any = None
    excluded: Exclusion | None = None

    @property
    def django_item(self):
        """What Django's ``Sitemap`` hooks take: the item, or ``(item, lang)`` with ``i18n``."""
        return self.item if self.lang is None else (self.item, self.lang)


def _language(lang):
    return translation.override(lang) if lang is not None else nullcontext()


@dataclass
class _Run:
    """The state of one ``get_urls`` call."""

    sitemap: Any
    domain: str | None
    site_id: Any
    resolved: dict = field(default_factory=dict)


_RUN: ContextVar[_Run | None] = ContextVar("seo_suite_sitemap_run", default=None)


def _lastmod_attributes(model) -> int:
    """How many of :data:`LASTMOD_FIELD_NAMES` instances of ``model`` may carry (fields or not)."""
    return sum(1 for name in LASTMOD_FIELD_NAMES if hasattr(model, name))


def _django_latest(values):
    """Django's ``Sitemap.get_latest_lastmod``: the maximum, or ``None`` if one is missing."""
    try:
        return max(values, default=None)
    except TypeError:
        return None


class SeoSitemap(Sitemap):
    """Sitemap whose ``location`` is the object's resolved SEO canonical."""

    #: Leave out items whose resolved ``robots`` contains ``noindex`` (or ``none``).
    exclude_noindex = True

    #: Leave out items whose resolved canonical is on another host than the sitemap. Off by
    #: default: such an item is listed at its own location (``get_absolute_url``), as in 0.4.0.
    exclude_cross_host_canonical = False

    #: Clean ``lastmod`` values before they are written: drop values in the future, cut
    #: microseconds and make naive datetimes aware. Off by default: values are written as
    #: :meth:`lastmod` returns them, and the index's ``lastmod`` is set only when every item
    #: has one, as Django does.
    lastmod_cleanup = False

    #: Clean the ``<loc>`` values of a page: a location two items share is listed once, and
    #: a non-ASCII path taken from the canonical is percent-encoded (``/café/`` ->
    #: ``/caf%C3%A9/``), as the protocol asks. Off by default: written as 0.4.0 wrote them.
    location_cleanup = False

    #: Date or datetime field for ``lastmod`` and the index's ``MAX()``. ``AUTO``: the first
    #: of ``updated_at``, ``modified``, ``date_modified``, ``updated``, ``last_modified`` on
    #: the model of ``items()``. ``None``: no ``lastmod``.
    lastmod_field: Any = AUTO

    #: Models whose saves expire cached sitemap pages (``SITEMAP_CACHE_TTL``). ``None``: the
    #: model of ``items()``. List related models that ``get_absolute_url`` reads here.
    cache_models: Any = None

    #: Attributes of an item read by the default :meth:`images`: file fields (an empty
    #: file is skipped) or URL strings. Attributes the item lacks, relation fields (no
    #: query is made for them) and values of other types are ignored without a warning.
    #: Empty by default: images are listed only for the fields named here (``("cover",)``).
    image_fields: Any = ()

    #: Lookups passed to ``prefetch_related_objects`` on the listed items of a page, once,
    #: before :meth:`images` runs (``("photos",)`` for a gallery). Empty: nothing is prefetched.
    entry_prefetch_related: Any = ()

    @property
    def limit(self) -> int:
        """URLs per page: ``SEO_SUITE["SITEMAP_PAGE_SIZE"]``, else Django's 50,000 (as in 0.4.0).

        A subclass may set ``limit = 10_000`` as a class attribute, or an instance
        ``self.limit = 10_000``. With ``i18n`` a page holds ``limit // languages`` items.
        """
        from ..conf import get_settings
        from .checks import valid_page_size

        own = self.__dict__.get("_seo_limit")
        if own is not None:
            return own
        size = get_settings()["SITEMAP_PAGE_SIZE"]
        # A wrong value is reported by check E048 and ignored here.
        return size if size is not None and valid_page_size(size) else Sitemap.limit

    @limit.setter
    def limit(self, value: int) -> None:
        self.__dict__["_seo_limit"] = value

    # -- public hooks ----------------------------------------------------------
    def include_item(self, item) -> bool:
        """``False`` leaves ``item`` out before it is resolved. Cheap checks only: it runs per item."""
        return True

    def images(self, item):
        """Images of ``item``'s page: URL strings, files (``FieldFile``) or :class:`SitemapImage`.

        Root-relative URLs get the sitemap's protocol and domain; other hosts (a
        CDN) are kept. Read related rows from :attr:`entry_prefetch_related` or
        :meth:`prefetch_entries`, never with a query per item. The default reads
        :attr:`image_fields`.
        """
        names = (self.image_fields,) if isinstance(self.image_fields, str) else self.image_fields or ()
        values = (self._seo_image_attribute(item, name) for name in names)
        return [value for value in values if value and isinstance(value, (str, FieldFile, SitemapImage))]

    @staticmethod
    def _seo_image_attribute(item, name: str):
        """``getattr(item, name)``, except a model's relation field, which would query per item."""
        meta = getattr(item, "_meta", None)
        if meta is not None:
            try:
                if meta.get_field(name).is_relation:
                    return None
            except FieldDoesNotExist:
                pass
        return getattr(item, name, None)

    def is_stable_image_url(self, url: str) -> bool:
        """Whether ``url`` (absolute) may be published. Default: it carries no storage or CDN signature."""
        return not is_signed_url(url)

    def videos(self, item):
        """Videos of ``item``'s page: :class:`~seo_suite.sitemaps.videos.SitemapVideo` objects or mappings.

        Opt-in: the default lists no video, and no attribute is read. Return
        only the publisher's own videos whose watch page is this item's page.
        A video without a thumbnail, title, description, or a usable
        ``content_loc`` or ``player_loc`` is left out with a warning. Read
        related rows from :attr:`entry_prefetch_related` or
        :meth:`prefetch_entries`, never with a query per item.
        """
        return ()

    def is_stable_video_url(self, url: str) -> bool:
        """Whether a video, player or thumbnail ``url`` (absolute) may be published.

        Default: :meth:`is_stable_image_url`, so one override covers both.
        """
        return self.is_stable_image_url(url)

    def prefetch_entries(self, items: list) -> None:
        """Load what :meth:`images` and :meth:`videos` read for the listed ``items`` of one page.

        Called once per page with the items that are listed (after every
        exclusion). The default runs ``prefetch_related_objects(items,
        *entry_prefetch_related)``. Override it to attach data loaded another
        way; a raising override is logged and the page still renders.
        """
        if self.entry_prefetch_related and items and hasattr(items[0], "_meta"):
            prefetch_related_objects(items, *self.entry_prefetch_related)

    def seo_metadata(self, item):
        """The resolved metadata of ``item`` in the active language (``None`` if resolution failed).

        Inside a page it reuses the page's resolution, so :meth:`images` can read
        ``seo_metadata(item).og.get("image")`` without resolving again.
        """
        return self._seo_record(item)[1]

    def get_seo_site_id(self, site):
        """The site id the items are resolved for, from the ``site`` Django passes to ``get_urls``.

        A ``django.contrib.sites`` ``Site`` gives its ``id``. Without one (a ``RequestSite``,
        or no site at all) this falls back to ``get_current_site_id(None)``. Override it when
        ``SEO_SUITE["SITE_ID_RESOLVER"]`` numbers sites differently from ``django.contrib.sites``.
        """
        site_id = getattr(site, "id", None)
        if isinstance(site_id, int) and not isinstance(site_id, bool):
            return site_id
        from ..sites import get_current_site_id

        return get_current_site_id(None)

    # -- Django hooks ---------------------------------------------------------
    @property
    def paginator(self):
        return Paginator(self._seo_source()[0], self._seo_per_page())

    def _items(self):
        return self._seo_source()[0]

    def get_urls(self, page=1, site=None, protocol=None):
        return self._seo_get_urls(page, site, protocol)

    def _seo_get_urls(self, page, site, protocol, *, bounds: list | None = None) -> list[dict]:
        """``get_urls`` with the page boundaries of the index (``seo_suite.sitemaps.paging``)."""
        domain = self.get_domain(site)
        if indexing_blocked(host=domain):
            # Non-production deployment: list nothing (see seo_suite.guard).
            return []
        token = _RUN.set(_Run(self, domain, self.get_seo_site_id(site)))
        try:
            entries = self._seo_entries(self._seo_page_items(page, bounds))
            urls = self._seo_urls([e for e in entries if e.excluded is None], self.get_protocol(protocol), domain)
        finally:
            _RUN.reset(token)
        # Django's own views read ``latest_lastmod`` after ``get_urls``.
        page_latest = latest(url["lastmod"] for url in urls)
        if page_latest is not None:
            self.latest_lastmod = page_latest
        else:
            self.__dict__.pop("latest_lastmod", None)
        return urls

    def _seo_candidates(self, page, site, *, bounds: list | None = None) -> list[_Entry] | None:
        """Every URL candidate of a page with its :class:`Exclusion` (``None``: listed), resolved.

        ``None`` while the indexing guard is on for the sitemap's domain. The rules
        run in the order of :class:`Exclusion`; a later rule is not tried for an
        excluded candidate. Duplicate ``<loc>`` values are not collapsed here.
        """
        domain = self.get_domain(site)
        if indexing_blocked(host=domain):
            return None
        token = _RUN.set(_Run(self, domain, self.get_seo_site_id(site)))
        try:
            return self._seo_entries(self._seo_page_items(page, bounds))
        finally:
            _RUN.reset(token)

    def _seo_listed_locations(self, items: list, site, protocol=None) -> list[tuple[Any, str]] | None:
        """``(item, absolute URL)`` of every listed candidate of ``items`` (IndexNow).

        The same rules as a page (``include_item``, ``SITEMAP_EXCLUDE``, noindex,
        cross-host canonical); ``items`` are not checked against ``items()``.
        ``None`` while the indexing guard is on for the sitemap's domain.
        """
        domain = self.get_domain(site)
        if indexing_blocked(host=domain):
            return None
        token = _RUN.set(_Run(self, domain, self.get_seo_site_id(site)))
        try:
            entries = [entry for entry in self._seo_entries(list(items)) if entry.excluded is None]
            scheme = self.get_protocol(protocol or "https")  # Django 4.2 would default to http
            return [(entry.item, f"{scheme}://{domain}{self._location(entry.django_item)}") for entry in entries]
        finally:
            _RUN.reset(token)

    def _seo_inspect(self, items: list, site, protocol=None, *, with_urls: bool = True):
        """``(entries, urls)`` for ``items``: every candidate with its :class:`Exclusion`, and the
        URL dicts of the kept ones (``[]`` without ``with_urls``). Used by the explain tools.

        The same rules as a page; ``items`` are not checked against ``items()``.
        ``None`` while the indexing guard is on for the sitemap's domain.
        """
        domain = self.get_domain(site)
        if indexing_blocked(host=domain):
            return None
        token = _RUN.set(_Run(self, domain, self.get_seo_site_id(site)))
        try:
            entries = self._seo_entries(list(items))
            if not with_urls:
                return entries, []
            kept = [entry for entry in entries if entry.excluded is None]
            return entries, self._seo_urls(kept, self.get_protocol(protocol or "https"), domain)
        finally:
            _RUN.reset(token)

    def _seo_run(self) -> _Run | None:
        run = _RUN.get()
        return run if run is not None and run.sitemap is self else None

    def location(self, item):
        _item, metadata, known_path = self._seo_record(item)
        canonical = (metadata.canonical_url or None) if metadata is not None else None
        location = self._seo_canonical_location(canonical) if canonical else None
        if location is not None:
            return location
        # The path read before resolution (no second get_absolute_url call).
        return known_path if known_path is not None else super().location(item)

    def _seo_canonical_location(self, canonical: str) -> str | None:
        """The canonical's path and query on this domain; ``None`` for a canonical on another host."""
        parts = urlsplit(canonical)
        run = self._seo_run()
        domain = run.domain if run is not None else None
        if parts.netloc and domain and parts.netloc.lower() != domain.lower():
            return None  # a cross-domain canonical: don't rewrite it onto this domain
        path = parts.path or "/"
        location = f"{path}?{parts.query}" if parts.query else path
        return iri_to_uri(location) if self.location_cleanup else location

    def lastmod(self, item):
        if self.lastmod_field is not AUTO:
            return getattr(item, self.lastmod_field, None) if self.lastmod_field else None
        # The first set attribute of LASTMOD_FIELD_NAMES, as 0.4.0 read it (fields or not).
        for attr in LASTMOD_FIELD_NAMES:
            value = getattr(item, attr, None)
            if value:
                return value
        return None

    def get_latest_lastmod(self):
        """The section's latest ``lastmod``, or ``None``; one query for a queryset with a field.

        Without :attr:`lastmod_cleanup` it is ``None`` unless every item has a value
        (Django's rule); with it, future values are left out first.
        """
        source, _keyed = self._seo_source()
        if isinstance(source, QuerySet):
            field = self._seo_lastmod_query_field(source.model)
            if field:
                return latest_in_queryset(source, field, cleanup=self.lastmod_cleanup)
            if not self._seo_lastmod_overridden() and (
                self.lastmod_field is not AUTO or not _lastmod_attributes(source.model)
            ):
                return None
        elif self.lastmod_field is None and not self._seo_lastmod_overridden():
            return None
        # Django's way: lastmod() of every item.
        values = (self.lastmod(item) for item in source)
        if self.lastmod_cleanup:
            return latest(clean_lastmod(value) for value in values)
        return _django_latest(values)

    # -- pages and the index ---------------------------------------------------
    def _seo_pages(self) -> SectionPages:
        """Page count, per-page ``lastmod`` and keyset boundaries, for the index."""
        source, keyed = self._seo_source()
        per_page = self._seo_per_page()
        if not keyed:
            num_pages = Paginator(source, per_page).num_pages
            return SectionPages(num_pages, [self.get_latest_lastmod()] * num_pages, None)
        field = self._seo_lastmod_query_field(source.model)
        pages = scan_pages(source, per_page, field, cleanup=self.lastmod_cleanup)
        if field is None and (self._seo_lastmod_overridden() or self.lastmod_field is AUTO):
            # lastmod() can't be read in SQL: every page gets the section's value.
            pages = SectionPages(pages.num_pages, [self.get_latest_lastmod()] * pages.num_pages, pages.bounds)
        return pages

    def _seo_lastmod_overridden(self) -> bool:
        return type(self).lastmod is not SeoSitemap.lastmod

    def _seo_lastmod_query_field(self, model) -> str | None:
        """The field whose ``MAX`` equals the latest ``lastmod()``, or ``None`` when items must be read.

        Not when a subclass overrides :meth:`lastmod`, nor, by default, when the model
        has more than one of :data:`LASTMOD_FIELD_NAMES` (a missing value falls back).
        """
        if self._seo_lastmod_overridden():
            return None
        field = self._seo_lastmod_field()
        if field and self.lastmod_field is AUTO and _lastmod_attributes(model) != 1:
            return None
        return field

    def _seo_source(self) -> tuple[Any, bool]:
        """``(items, keyed)``: the raw items in listing order, and whether they can be paged by key."""
        run = self._seo_run()
        if indexing_blocked(host=run.domain if run is not None else None):
            # Also reached by the sitemap index (paginator), outside get_urls: no
            # item is read or resolved on a guarded deployment.
            return [], False
        items = self._seo_items()
        keyed = keyset_source(items)
        return (items, False) if keyed is None else (keyed, True)

    def _seo_items(self):
        """The raw items before paging: ``items()``. A section type may narrow them (news: the window)."""
        return self.items()

    def _seo_per_page(self) -> int:
        if not self.i18n:
            return self.limit
        return max(1, self.limit // max(1, len(self._languages())))

    def _seo_page_items(self, page, bounds: list | None = None) -> list:
        source, keyed = self._seo_source()
        if keyed:
            return page_rows(source, self._seo_per_page(), page, bounds)
        return list(Paginator(source, self._seo_per_page()).page(page).object_list)

    def _seo_lastmod_field(self) -> str | None:
        if self.lastmod_field is not AUTO:
            return self.lastmod_field
        cached = self.__dict__.get("_seo_auto_field", AUTO)
        if cached is AUTO:
            cached = default_lastmod_field(getattr(self.items(), "model", None))
            self.__dict__["_seo_auto_field"] = cached
        return cached

    # -- filtering and resolution ----------------------------------------------
    def _seo_entries(self, items: list) -> list[_Entry]:
        """The page's URL candidates, each with its :class:`Exclusion` or ``None``; kept ones resolved."""
        patterns = exclude_patterns()
        entries, candidates = [], []
        for item in items:
            if not self.include_item(item):
                entries.append(_Entry(item, None, None, excluded=Exclusion.INCLUDE_ITEM))
                continue
            for lang in self.get_languages_for_item(item) if self.i18n else [None]:
                entry = _Entry(item, lang, self._seo_path(item, lang))
                if entry.path is not None and patterns and is_excluded(entry.path, patterns):
                    entry.excluded = Exclusion.SITEMAP_EXCLUDE
                else:
                    candidates.append(entry)
                entries.append(entry)
        self._seo_resolve_entries(candidates)
        for entry in candidates:
            entry.excluded = self._seo_exclusion(entry)
        return entries

    @staticmethod
    def _seo_path(item, lang) -> str | None:
        if not hasattr(item, "get_absolute_url"):
            return None
        try:
            with _language(lang):
                return item.get_absolute_url()
        except Exception:  # noqa: BLE001 - the default location will raise if it matters
            logger.debug("seo_suite: get_absolute_url() of sitemap item %r failed", item, exc_info=True)
            return None

    def _seo_resolve_entries(self, entries: list[_Entry]) -> None:
        """Resolve every entry, after one batched ``prefetch`` per provider."""
        from ..providers import Context
        from ..providers.prefetch import prefetch_providers

        run = self._seo_run()
        current = translation.get_language()
        contexts = [
            Context(
                object=entry.item,
                path=entry.path,
                site_id=run.site_id,
                language=entry.lang if entry.lang is not None else current,
                extra={"skip_schema": True},
            )
            for entry in entries
        ]
        prefetch_providers(contexts)
        for entry, context in zip(entries, contexts, strict=True):
            with _language(entry.lang):
                entry.metadata = self._seo_compute_context(context)
            run.resolved[(self._seo_item_key(entry.item), context.language)] = (entry.item, entry.metadata, entry.path)

    def _seo_exclusion(self, entry: _Entry) -> Exclusion | None:
        """The resolution-based rule that leaves ``entry`` out, if any (a failed resolution keeps it)."""
        metadata = entry.metadata
        if metadata is None:
            return None
        if self.exclude_noindex and is_noindex(metadata.robots):
            return Exclusion.NOINDEX
        if self.exclude_cross_host_canonical and self._seo_cross_host(metadata.canonical_url):
            return Exclusion.CROSS_HOST_CANONICAL
        return None

    def _seo_cross_host(self, canonical) -> bool:
        run = self._seo_run()
        domain = run.domain if run is not None else None
        if not canonical or not domain:
            return False
        netloc = urlsplit(canonical).netloc
        return bool(netloc) and netloc.lower() != domain.lower()

    # -- URL entries -------------------------------------------------------------
    def _seo_urls(self, entries: list[_Entry], protocol: str, domain: str) -> list[dict]:
        """Django's URL dicts for the kept entries; with ``location_cleanup`` a ``<loc>`` appears once."""
        kept_langs = self._seo_kept_languages(entries)
        # One location per (item, language), reused by the alternates of the other languages.
        locs = {
            (self._seo_item_key(entry.item), entry.lang): f"{protocol}://{domain}{self._location(entry.django_item)}"
            for entry in entries
        }
        urls, listed, seen = [], [], set()
        for entry in entries:
            item = entry.django_item
            loc = locs[(self._seo_item_key(entry.item), entry.lang)]
            if self.location_cleanup and loc in seen:
                continue
            seen.add(loc)
            listed.append(entry)
            priority = self._get("priority", item)
            urls.append(
                {
                    "item": item,
                    "location": loc,
                    "lastmod": self._seo_lastmod_value(item),
                    "changefreq": self._get("changefreq", item),
                    "priority": str(priority if priority is not None else ""),
                    "alternates": self._seo_alternates(entry, kept_langs, locs),
                }
            )
        self._seo_add_entries(urls, listed, protocol, domain)
        return urls

    def _seo_lastmod_value(self, item):
        value = self._get("lastmod", item)
        return clean_lastmod(value) if self.lastmod_cleanup else value

    # -- extra entries inside <url> (images; video and news reuse the step) ----------
    #: URL-dict key -> ``collect(sitemap, item, protocol, domain, location) -> list`` for each
    #: entry kind (``location``: the URL's ``<loc>``); the key's namespace is in
    #: ``entries.ENTRY_NAMESPACES``.
    _seo_entry_collectors = (
        ("images", collect_images),
        # video entries
        ("videos", collect_videos),
    )

    def _seo_add_entries(self, urls: list[dict], entries: list[_Entry], protocol: str, domain: str) -> None:
        """Add the extension entries (``images``, ``videos``) to the URL dicts, after one batched prefetch."""
        items = list({self._seo_item_key(entry.item): entry.item for entry in entries}.values())
        try:
            self.prefetch_entries(items)
        except Exception:  # noqa: BLE001 - the images are then read one by one
            logger.exception("seo_suite: prefetch_entries() of sitemap %s failed", type(self).__name__)
        for url, entry in zip(urls, entries, strict=True):
            with _language(entry.lang):
                for key, collect in self._seo_entry_collectors:
                    url[key] = collect(self, entry.item, protocol, domain, url["location"])

    def _seo_kept_languages(self, entries: list[_Entry]) -> dict:
        if not (self.i18n and self.alternates):
            return {}
        kept: dict = {}
        for entry in entries:
            kept.setdefault(self._seo_item_key(entry.item), []).append(entry.lang)
        return kept

    def _seo_alternates(self, entry: _Entry, kept_langs: dict, locs: dict) -> list[dict]:
        """hreflang alternates: the languages of the item that were not left out."""
        if not kept_langs:
            return []
        key = self._seo_item_key(entry.item)
        langs = kept_langs.get(key, [])
        alternates = [{"location": locs[(key, lang)], "lang_code": lang} for lang in langs]
        default = django_settings.LANGUAGE_CODE
        if self.x_default and default in langs:
            loc = locs[(key, default)].replace(f"/{default}/", "/", 1)
            alternates.append({"location": loc, "lang_code": "x-default"})
        return alternates

    # -- resolution of one item --------------------------------------------------
    def _seo_resolve(self, item):
        """Resolve ``item`` through the resolver (no cache, no signal, no JSON-LD)."""
        return self._seo_record(item)[1]

    def _seo_record(self, item) -> tuple:
        """``(item, metadata, path)`` of ``item`` in the active language; resolved once per call."""
        language = translation.get_language()
        run = self._seo_run()
        cache = run.resolved if run is not None else None
        key = None
        if cache is not None:
            key = (self._seo_item_key(item), language)
            hit = cache.get(key)
            # The item is kept alongside the result so an ``id()`` key can't be
            # reused by another object during the call.
            if hit is not None and (key[0][0] != "id" or hit[0] is item):
                return hit
        site_id = run.site_id if run is not None else self.get_seo_site_id(None)
        record = (item, self._seo_compute(item, language, site_id), None)
        if cache is not None:
            cache[key] = record
        return record

    @staticmethod
    def _seo_item_key(item):
        meta = getattr(item, "_meta", None)
        pk = getattr(item, "pk", None)
        if meta is not None and pk is not None:
            return (meta.label_lower, pk)
        return ("id", id(item))

    @staticmethod
    def _seo_compute(item, language, site_id):
        from ..providers import Context

        path = SeoSitemap._seo_path(item, None)
        context = Context(object=item, path=path, site_id=site_id, language=language, extra={"skip_schema": True})
        return SeoSitemap._seo_compute_context(context)

    @staticmethod
    def _seo_compute_context(context):
        from ..resolver import get_resolver

        try:
            return get_resolver().compute(context)
        except Exception:  # noqa: BLE001 - a bad item must not break the sitemap
            logger.exception("SEO resolution for sitemap item %r failed", context.object)
            return None
