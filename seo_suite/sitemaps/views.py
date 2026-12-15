"""The sitemap index and section views of ``seo_suite.sitemaps.urls``.

* ``/sitemap.xml``: every page of every section of ``SEO_SUITE["SITEMAPS"]``,
  each with the latest ``lastmod`` of its own items.
* ``/sitemap-<section>.xml?p=<n>``: one page of one section.

Neither needs ``django.contrib.sitemaps`` or ``django.contrib.sites`` in
``INSTALLED_APPS`` (the domain comes from ``Site`` when installed, else from the
request). Responses carry ``X-Robots-Tag: noindex`` and, when every entry has a
``lastmod``, ``Last-Modified``. With ``SITEMAP_CACHE_TTL`` the rendered XML is
cached (``seo_suite.sitemaps.cache``). While the indexing guard is active for
the request's host, both list nothing.
"""

from __future__ import annotations

from django.contrib.sites.shortcuts import get_current_site
from django.core.paginator import EmptyPage, PageNotAnInteger
from django.http import Http404, HttpResponse
from django.urls import reverse
from django.utils.http import http_date

from ..guard import indexing_blocked
from ..sites import get_current_site_id
from . import cache
from .discovery import get_sitemaps
from .lastmod import comparable
from .render import RenderedPage, index_entries, render_index, render_section_page, render_urlset

INDEX_SECTION = "_index"


def _response(rendered: RenderedPage) -> HttpResponse:
    response = HttpResponse(rendered.content, content_type="application/xml; charset=utf-8")
    response["X-Robots-Tag"] = "noindex"
    if rendered.last_modified is not None:
        response["Last-Modified"] = http_date(comparable(rendered.last_modified).timestamp())
    return response


def _cached(key, render) -> HttpResponse:
    """Serve the page stored under ``key``, or ``render()`` it and store it."""
    stored = cache.get(key)
    if stored is None:
        rendered = render()
        cache.put(key, (rendered.content, rendered.last_modified))
    else:
        rendered = RenderedPage(*stored)
    return _response(rendered)


def index(request):
    """``<sitemapindex>`` with one entry per page of each section."""
    if indexing_blocked(request=request):
        return _response(render_index([]))
    site = get_current_site(request)
    site_id = get_current_site_id(request)
    gens = cache.generations() if cache.cache_ttl() else None
    key = cache.page_key(INDEX_SECTION, 1, (site_id, request.scheme, site.domain, request.path), gens)

    match = getattr(request, "resolver_match", None)
    namespace = match.namespace if match is not None and match.namespace else None

    def page_location(name, sitemap, number):
        protocol = sitemap.get_protocol(request.scheme)
        # Links follow the include that served this index (its instance namespace), so an
        # index included under another prefix links to the pages under that prefix. The
        # cache key holds request.path for the same reason: one cached index per prefix.
        path = reverse("seo_suite_sitemaps:section", kwargs={"section": name}, current_app=namespace)
        location = f"{protocol}://{site.domain}{path}"
        return location if number == 1 else f"{location}?p={number}"

    def keep_bounds(name, pages):
        if pages.bounds is not None:
            cache.put(cache.bounds_key(name, site_id, site.domain, gens), pages.bounds)

    return _cached(key, lambda: render_index(index_entries(get_sitemaps(), page_location, keep_bounds)))


def sitemap(request, section):
    """One page (``?p=``, default 1) of one section; 404 for an unknown section or page."""
    sitemaps = get_sitemaps()
    if section not in sitemaps:
        raise Http404(f"No sitemap section {section!r}")
    page = request.GET.get("p", "1")
    if not (page.isascii() and page.isdigit()) or len(page) > 7 or int(page) < 1:
        raise Http404(f"No page {page!r}")
    page = int(page)
    if indexing_blocked(request=request):
        return _response(RenderedPage(render_urlset([])))
    site = get_current_site(request)
    site_id = get_current_site_id(request)
    gens = cache.generations() if cache.cache_ttl() else None
    key = cache.page_key(section, page, (site_id, request.scheme, site.domain), gens)
    bounds = cache.get(cache.bounds_key(section, site_id, site.domain, gens))

    def render():
        try:
            return render_section_page(sitemaps[section], page, site, request.scheme, bounds)
        except (EmptyPage, PageNotAnInteger):
            raise Http404(f"No page {page} in section {section!r}") from None

    return _cached(key, render)
