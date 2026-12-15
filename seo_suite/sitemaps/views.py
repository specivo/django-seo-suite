"""The sitemap index and section views of ``seo_suite.sitemaps.urls``.

* ``/sitemap.xml``: every page of every public section of ``SEO_SUITE["SITEMAPS"]``,
  each with the latest ``lastmod`` of its own items (404 when
  ``SITEMAP_HIDDEN["public_index"]`` is ``False``).
* ``/sitemap-<section>.xml?p=<n>``: one page of one public section.
* the hidden paths of ``SITEMAP_HIDDEN`` (``seo_suite.sitemaps.hidden``): the
  hidden index and the hidden sections' pages.

Neither needs ``django.contrib.sitemaps`` or ``django.contrib.sites`` in
``INSTALLED_APPS`` (the domain comes from ``Site`` when installed, else from the
request). Responses carry ``X-Robots-Tag: noindex`` and, when every entry has a
``lastmod``, ``Last-Modified``. With ``SITEMAP_CACHE_TTL`` the rendered XML is
cached (``seo_suite.sitemaps.cache``); hidden responses use keys of their own.
While the indexing guard is active for the request's host, all list nothing.
"""

from __future__ import annotations

import logging

from django.contrib.sites.shortcuts import get_current_site
from django.core.paginator import EmptyPage, PageNotAnInteger
from django.http import Http404, HttpResponse, HttpResponseNotFound
from django.urls import get_resolver, reverse
from django.utils.cache import patch_cache_control
from django.utils.http import http_date

from ..guard import indexing_blocked
from ..sites import get_current_site_id
from . import cache
from .discovery import get_sitemap_classes, get_sitemaps
from .hidden import HiddenTarget, hidden_sitemaps
from .lastmod import comparable
from .render import RenderedPage, index_entries, render_index, render_section_page, render_urlset

logger = logging.getLogger("seo_suite")

INDEX_SECTION = "_index"
HIDDEN = "hidden"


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


def _namespace(request) -> str | None:
    match = getattr(request, "resolver_match", None)
    return match.namespace if match is not None and match.namespace else None


def _index(request, sitemaps: dict, link, variant: str = "") -> HttpResponse:
    """``<sitemapindex>`` of ``sitemaps``; ``link(name)`` is the path of a section's first page."""
    if indexing_blocked(request=request):
        return _response(render_index([]))
    site = get_current_site(request)
    site_id = get_current_site_id(request)
    gens = cache.generations() if cache.cache_ttl() else None
    # The key holds the index's own path (one cached index per include prefix or hidden
    # path), the sections it lists (an index cached before a section became hidden is
    # never served after) and the variant (hidden keys never equal public ones).
    scope = (site_id, request.scheme, site.domain, request.path, tuple(sitemaps), variant)
    key = cache.page_key(INDEX_SECTION, 1, scope, gens)

    def page_location(name, sitemap, number):
        location = f"{sitemap.get_protocol(request.scheme)}://{site.domain}{link(name)}"
        return location if number == 1 else f"{location}?p={number}"

    def keep_bounds(name, pages):
        if pages.bounds is not None:
            cache.put(cache.bounds_key(name, site_id, site.domain, gens, variant), pages.bounds)

    return _cached(key, lambda: render_index(index_entries(sitemaps, page_location, keep_bounds)))


def _section(request, sitemap, section: str, variant: str = "") -> HttpResponse:
    """One page (``?p=``, default 1) of ``sitemap``. 404 messages name nothing under a hidden path."""
    page = request.GET.get("p", "1")
    if not (page.isascii() and page.isdigit()) or len(page) > 7 or int(page) < 1:
        raise Http404() if variant else Http404(f"No page {page!r}")
    page = int(page)
    if indexing_blocked(request=request):
        return _response(RenderedPage(render_urlset([])))
    site = get_current_site(request)
    site_id = get_current_site_id(request)
    gens = cache.generations() if cache.cache_ttl() else None
    key = cache.page_key(section, page, (site_id, request.scheme, site.domain, variant), gens)
    bounds = cache.get(cache.bounds_key(section, site_id, site.domain, gens, variant))

    def render():
        try:
            return render_section_page(sitemap, page, site, request.scheme, bounds)
        except (EmptyPage, PageNotAnInteger):
            raise (Http404() if variant else Http404(f"No page {page} in section {section!r}")) from None

    return _cached(key, render)


def index(request):
    """The public index: one entry per page of each public section."""
    if not hidden_sitemaps().public_index:
        raise Http404("No sitemap index")
    namespace = _namespace(request)

    def link(name):
        # Links follow the include that served this index (its instance namespace), so an
        # index included under another prefix links to the pages under that prefix.
        return reverse("seo_suite_sitemaps:section", kwargs={"section": name}, current_app=namespace)

    return _index(request, get_sitemaps(), link)


def sitemap(request, section):
    """One page of one public section; 404 for an unknown or hidden section or page."""
    sitemaps = get_sitemaps()
    if section not in sitemaps:
        raise Http404(f"No sitemap section {section!r}")
    return _section(request, sitemaps[section], section)


def _not_found(request) -> HttpResponse:
    """The project's own 404 page, as for any unknown URL."""
    try:
        callback = get_resolver(getattr(request, "urlconf", None)).resolve_error_handler(404)
        return callback(request, exception=Http404())
    except Exception:  # noqa: BLE001 - a broken handler must not reveal more than a bare 404
        return HttpResponseNotFound()


def hidden(request, target: HiddenTarget):
    """A hidden index or hidden section page (the converter matched ``target``)."""
    from .crawlers import is_verified_crawler

    config = hidden_sitemaps()
    if config.verify_crawlers:
        response = None
        if is_verified_crawler(request, config):
            try:
                response = _hidden(request, target, config)
            except Http404:
                response = None
        if response is None:
            response = _not_found(request)
        # No shared cache may give a verified answer (or a refusal) to someone else.
        patch_cache_control(response, private=True, no_store=True)
        return response
    return _hidden(request, target, config)


def _hidden_sitemap_instances(config) -> dict:
    """New instances of the mounted hidden sections only (public classes are not instantiated)."""
    sitemaps = {}
    for name, cls in get_sitemap_classes(include_hidden=True).items():
        if name not in config.section_paths:
            continue
        try:
            sitemaps[name] = cls()
        except Exception:  # noqa: BLE001 - a sitemap that cannot be built must not break the others
            logger.exception("seo_suite: could not create the sitemap of hidden section %r; section skipped", name)
    return sitemaps


def _hidden(request, target: HiddenTarget, config) -> HttpResponse:
    sitemaps = _hidden_sitemap_instances(config)
    if target.section is None:
        namespace = _namespace(request)

        def link(name):
            target_path = config.section_paths[name]
            return reverse("seo_suite_sitemaps:hidden", kwargs={"target": target_path}, current_app=namespace)

        return _index(request, sitemaps, link, HIDDEN)
    if target.section not in sitemaps:
        raise Http404()
    return _section(request, sitemaps[target.section], target.section, HIDDEN)
