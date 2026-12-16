"""URLconf of ``tests/test_middleware_order.py``: a page, an ``APPEND_SLASH`` target, an i18n page."""

from django.conf.urls.i18n import i18n_patterns
from django.http import HttpResponse
from django.urls import path

#: How many times ``page`` ran: a cache hit does not run it.
CALLS = {"page": 0}


def page(request):
    CALLS["page"] += 1
    return HttpResponse("<!doctype html><html><head><title>Page</title></head><body>page</body></html>")


urlpatterns = [
    path("page/", page),
    path("needs-slash/", page),
]

urlpatterns += i18n_patterns(path("about/", page))
