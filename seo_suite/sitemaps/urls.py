"""URLs of the sitemap index and its sections. Include them in your root URLconf::

    from django.urls import include, path

    urlpatterns = [
        # ...
        path("", include("seo_suite.sitemaps.urls")),  # /sitemap.xml, /sitemap-<section>.xml
    ]

The sections come from ``SEO_SUITE["SITEMAPS"]``. List ``"/sitemap.xml"`` in
``SEO_SUITE["ROBOTS_SITEMAP_URLS"]`` so robots.txt points crawlers at the index.
"""

from django.urls import path

from . import views

app_name = "seo_suite_sitemaps"

urlpatterns = [
    path("sitemap.xml", views.index, name="index"),
    path("sitemap-<slug:section>.xml", views.sitemap, name="section"),
]
