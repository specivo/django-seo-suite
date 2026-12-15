from django.conf.urls.i18n import i18n_patterns
from django.contrib import admin
from django.http import HttpResponse
from django.urls import include, path


def about(request):
    return HttpResponse("ok")


urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("seo_suite.urls")),  # serves /robots.txt
    # --- sitemaps: /sitemap.xml and /sitemap-<section>.xml ---
    path("", include("seo_suite.sitemaps.urls")),
    # the same views under an unadvertised prefix (instance namespace of their own)
    path("h1dd3n/", include("seo_suite.sitemaps.urls", namespace="seo_suite_sitemaps_prefixed")),
]

urlpatterns += i18n_patterns(
    path("about/", about, name="about"),
)
