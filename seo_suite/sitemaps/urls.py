"""URLs of the sitemap index and its sections. Include them in your root URLconf::

    from django.urls import include, path

    urlpatterns = [
        # ...
        path("", include("seo_suite.sitemaps.urls")),  # /sitemap.xml, /sitemap-<section>.xml
    ]

The sections come from ``SEO_SUITE["SITEMAPS"]``. List ``"/sitemap.xml"`` in
``SEO_SUITE["ROBOTS_SITEMAP_URLS"]`` so robots.txt points crawlers at the index.

The same include serves the hidden sitemaps of ``SEO_SUITE["SITEMAP_HIDDEN"]``
(URL name ``hidden``): its converter matches only the configured hidden paths,
so every other URL falls through to the project's next patterns. Never list a
hidden path in ``ROBOTS_SITEMAP_URLS``.
"""

from django.urls import path

from . import views
from .hidden import CONVERTER_NAME, register_converter

register_converter()

app_name = "seo_suite_sitemaps"

urlpatterns = [
    path("sitemap.xml", views.index, name="index"),
    path("sitemap-<slug:section>.xml", views.sitemap, name="section"),
    # --- hidden sitemaps (SITEMAP_HIDDEN): no secret in the pattern itself ---
    path(f"<{CONVERTER_NAME}:target>", views.hidden, name="hidden"),
]
