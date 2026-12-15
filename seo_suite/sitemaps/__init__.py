"""Sitemaps: ``SeoSitemap``, section discovery, the index and section views, static files.

Public names (SemVer):

* :class:`SeoSitemap` (``seo_suite.sitemaps.base``): a ``django.contrib.sitemaps.Sitemap``
  driven by the resolver; works with Django's own sitemap views too.
* :func:`get_sitemaps` / :func:`get_sitemap_classes` / :func:`sitemap_sections`
  (``seo_suite.sitemaps.discovery``): which sections the project serves, from
  ``SEO_SUITE["SITEMAPS"]`` (``sitemap_sections`` also lists unusable entries with the reason).
* ``SeoSitemap`` hooks and attributes: ``include_item``, ``get_seo_site_id``, ``limit``,
  ``lastmod_field`` (``AUTO``), ``lastmod_cleanup``, ``location_cleanup``, ``exclude_noindex``,
  ``exclude_cross_host_canonical``, ``cache_models``. Methods and attributes starting with ``_seo`` are internal.
* ``seo_suite.sitemaps.urls``: ``/sitemap.xml`` (index) and ``/sitemap-<section>.xml``.
* Images (``seo_suite.sitemaps.entries``): ``SeoSitemap.images(item)``, ``image_fields``,
  ``entry_prefetch_related``, ``prefetch_entries(items)``, ``is_stable_image_url(url)``,
  ``seo_metadata(item)``; :class:`SitemapImage`, :class:`UnstableImageURL`, :func:`is_signed_url`,
  ``IMAGE_NAMESPACE``, ``MAX_IMAGES_PER_URL``.
* Videos (``seo_suite.sitemaps.videos``), opt-in: ``SeoSitemap.videos(item)``,
  ``is_stable_video_url(url)``; :class:`SitemapVideo`, :class:`UnstableVideoURL`,
  ``VIDEO_NAMESPACE``, ``MAX_DESCRIPTION_LENGTH``, ``MIN_DURATION``, ``MAX_DURATION``, ``MAX_VIDEOS_PER_URL``.
* News (``seo_suite.sitemaps.news``), opt-in section type: :class:`NewsSitemap` (``publication_name``,
  ``publication_date_field``, ``news_window``; hooks ``news_publication_name``, ``news_language``,
  ``news_publication_date``, ``news_title``, ``news_window_bounds``), :class:`SitemapNews`,
  :func:`google_news_language`, ``NEWS_NAMESPACE``, ``MAX_NEWS_URLS``, ``NEWS_WINDOW``.
* The templates ``seo_suite/sitemap.xml`` (context ``urlset``, ``namespaces``) and
  ``seo_suite/sitemap_index.xml`` (``sitemaps`` with ``location``, ``last_mod``). URL dicts
  may gain keys in later releases (image, video and news entries).
* Hidden sitemaps (``SEO_SUITE["SITEMAP_HIDDEN"]``): :func:`hidden_sitemaps`,
  :class:`HiddenSitemaps`, :class:`HiddenTarget`, :func:`generate_secret_path`
  (``seo_suite.sitemaps.hidden``); ``get_sitemaps(include_hidden=True)``.
* ``manage.py seo_sitemap build``: the same pages written as static files. The command
  and its exit codes are public; ``seo_suite.sitemaps.build`` itself is internal.

Importing this package needs neither ``django.contrib.sitemaps`` nor
``django.contrib.sites`` in ``INSTALLED_APPS``.
"""

from .base import AUTO, SeoSitemap
from .discovery import SitemapSection, get_sitemap_classes, get_sitemaps, sitemap_sections
from .hidden import HiddenSitemaps, HiddenTarget, generate_secret_path, hidden_sitemaps

__all__ = [
    "AUTO",
    "SeoSitemap",
    "SitemapSection",
    "get_sitemap_classes",
    "get_sitemaps",
    "sitemap_sections",
    # hidden sitemaps
    "HiddenSitemaps",
    "HiddenTarget",
    "generate_secret_path",
    "hidden_sitemaps",
]

# Images (0.5.0).
from .entries import (  # noqa: E402
    IMAGE_NAMESPACE,
    MAX_IMAGES_PER_URL,
    SitemapImage,
    UnstableImageURL,
    is_signed_url,
)

__all__ += ["IMAGE_NAMESPACE", "MAX_IMAGES_PER_URL", "SitemapImage", "UnstableImageURL", "is_signed_url"]

# Videos (0.5.0).
from .entries import VIDEO_NAMESPACE  # noqa: E402
from .videos import (  # noqa: E402
    MAX_DESCRIPTION_LENGTH,
    MAX_DURATION,
    MAX_VIDEOS_PER_URL,
    MIN_DURATION,
    SitemapVideo,
    UnstableVideoURL,
)

__all__ += [
    "MAX_DESCRIPTION_LENGTH",
    "MAX_DURATION",
    "MAX_VIDEOS_PER_URL",
    "MIN_DURATION",
    "SitemapVideo",
    "UnstableVideoURL",
    "VIDEO_NAMESPACE",
]

# News (0.5.0).
from .entries import NEWS_NAMESPACE  # noqa: E402
from .news import MAX_NEWS_URLS, NEWS_WINDOW, NewsSitemap, SitemapNews, google_news_language  # noqa: E402

__all__ += ["MAX_NEWS_URLS", "NEWS_NAMESPACE", "NEWS_WINDOW", "NewsSitemap", "SitemapNews", "google_news_language"]
