"""A URLconf without ``seo_suite.urls`` (IndexNow check W044)."""

from django.http import HttpResponse
from django.urls import path

urlpatterns = [path("", lambda request: HttpResponse("home"))]
