"""``seo_suite.urls`` under a prefix: the key file is ``/shop/<KEY>.txt`` (IndexNow check W044, keyLocation)."""

from django.urls import include, path

urlpatterns = [path("shop/", include("seo_suite.urls"))]
