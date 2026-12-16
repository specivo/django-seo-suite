"""URLconf of the link checker performance test: every page has ten links.

Page ``n`` of ``COUNT`` links to five other pages, two shared targets (``/t/<0..1999>/``),
one missing page (``/t/gone-<0..49>/``), one redirect (``/r/<0..99>/``) and one static
file (``/static/app-<0..19>.css``; ``app-19.css`` is missing). Its head comes from the
package (``{% seo_head %}``), so each page also reads the database.
"""

from django.http import Http404, HttpResponse, HttpResponsePermanentRedirect
from django.template import engines
from django.urls import path

COUNT = {"pages": 1}
_HEAD = "{% load seo_suite %}<html><head>{% seo_head %}</head><body><main>"


def links(n: int) -> list[str]:
    count = COUNT["pages"]
    found = [f"/seo/page-{(n * 7919 * k + k) % count}/" for k in range(1, 6)]
    found += [f"/t/{n % 2000}/", f"/t/{(n * 31) % 2000}/", f"/t/gone-{n % 50}/", f"/r/{n % 100}/"]
    return [*found, f"/static/app-{n % 20}.css"]


def page(request, number):
    body = "".join(f'<p>Paragraph {k} of page {number}. <a href="{href}">link {k}</a></p>'
                   for k, href in enumerate(links(number)))  # fmt: skip
    head = engines["django"].from_string(_HEAD).render({}, request)
    return HttpResponse(f"{head}{body}</main></body></html>")


def shared(request, number):
    return HttpResponse(f"<html><head><title>Target {number}</title></head><body>t</body></html>")


def gone(request, number):
    raise Http404("gone")


def moved(request, number):
    return HttpResponsePermanentRedirect(f"/t/{number}/")


urlpatterns = [
    path("seo/page-<int:number>/", page),
    path("t/gone-<int:number>/", gone),
    path("t/<int:number>/", shared),
    path("r/<int:number>/", moved),
]
