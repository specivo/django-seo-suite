"""Rendering sitemap pages and the index with the package's templates.

Used by the views (``seo_suite.sitemaps.views``) and by ``seo_sitemap build``.
The templates ``seo_suite/sitemap.xml`` and ``seo_suite/sitemap_index.xml`` are
public: override them like the other partials. They also work with Django's own
``sitemap`` and ``index`` views (``template_name="seo_suite/sitemap.xml"``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.template.loader import render_to_string

from .lastmod import latest
from .paging import SectionPages

logger = logging.getLogger("seo_suite")

SITEMAP_TEMPLATE = "seo_suite/sitemap.xml"
INDEX_TEMPLATE = "seo_suite/sitemap_index.xml"

#: XML namespace of hreflang alternates, declared only on pages that have some.
XHTML_NAMESPACE = ("xhtml", "http://www.w3.org/1999/xhtml")


@dataclass
class IndexEntry:
    """One ``<sitemap>`` of the index. The attribute names are those of Django's ``SitemapIndexItem``."""

    location: str
    last_mod: Any = None


@dataclass
class RenderedPage:
    content: str
    #: The latest ``lastmod`` of the page when every entry has one (``Last-Modified``).
    last_modified: Any = None


def namespaces_for(urls: list[dict]) -> list[tuple[str, str]]:
    """The extra namespaces a page uses."""
    return [XHTML_NAMESPACE] if any(url.get("alternates") for url in urls) else []


def render_urlset(urls: list[dict]) -> str:
    return render_to_string(SITEMAP_TEMPLATE, {"urlset": urls, "namespaces": namespaces_for(urls)})


def render_section_page(sitemap, page, site, protocol: str, bounds: list | None = None) -> RenderedPage:
    """Render page ``page`` of ``sitemap``. Raises Django's ``EmptyPage``/``PageNotAnInteger``."""
    from .base import SeoSitemap

    if isinstance(sitemap, SeoSitemap):
        urls = sitemap._seo_get_urls(page, site, protocol, bounds=bounds)
    else:
        urls = sitemap.get_urls(page=page, site=site, protocol=protocol)
    return RenderedPage(render_urlset(urls), latest(url.get("lastmod") for url in urls) if urls else None)


def section_pages(sitemap) -> SectionPages:
    """Pages of any ``Sitemap``: ``SeoSitemap``'s keyset scan, else Django's paginator and section ``lastmod``."""
    from .base import SeoSitemap

    if isinstance(sitemap, SeoSitemap):
        return sitemap._seo_pages()
    num_pages = sitemap.paginator.num_pages
    return SectionPages(num_pages, [sitemap.get_latest_lastmod()] * num_pages, None)


def index_entries(
    sections: dict, page_location: Callable[[str, Any, int], str], on_pages: Callable | None = None
) -> list[IndexEntry]:
    """``<sitemap>`` entries for every page of every section.

    ``page_location(name, sitemap, number)`` builds a page's URL. ``on_pages(name,
    pages)`` receives each section's :class:`SectionPages` (the views cache the
    boundaries). A section that fails is logged and left out of the index.
    """
    entries: list[IndexEntry] = []
    for name, sitemap in sections.items():
        try:
            pages = section_pages(sitemap)
        except Exception:  # noqa: BLE001 - one broken section must not take the index down
            logger.exception("seo_suite: sitemap section %r failed; left out of the index", name)
            continue
        if on_pages is not None:
            on_pages(name, pages)
        for number in range(1, pages.num_pages + 1):
            lastmod = pages.lastmods[number - 1] if number <= len(pages.lastmods) else None
            entries.append(IndexEntry(page_location(name, sitemap, number), lastmod))
    return entries


def render_index(entries: list[IndexEntry]) -> RenderedPage:
    return RenderedPage(
        render_to_string(INDEX_TEMPLATE, {"sitemaps": entries}),
        latest(entry.last_mod for entry in entries) if entries else None,
    )
