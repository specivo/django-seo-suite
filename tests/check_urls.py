"""URLconf of the ``seo_check`` tests: every path answers what ``PAGES`` says, robots.txt what ``ROBOTS`` says.

Tests fill ``PAGES`` (path -> :class:`Spec`) and ``SITEMAP_PATHS`` (what the ``pages``
sitemap section lists); the ``reset`` fixture in the tests empties them.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.contrib.sitemaps import Sitemap
from django.core.mail import send_mail
from django.db import transaction
from django.http import HttpResponse
from django.urls import re_path

from tests.testapp.models import ProbeTick

HOST = "www.example.com"


@dataclass
class Spec:
    status: int = 200
    title: str | None = None
    titles: tuple = ()
    description: str | None = None
    canonical: str | None = "self"
    canonicals: tuple = ()
    robots: str | None = None
    hreflang: tuple = ()
    headers: dict = field(default_factory=dict)
    extra: str = ""
    body: str = "Some words."
    content_type: str = "text/html; charset=utf-8"
    raw: str | None = None


PAGES: dict[str, Spec] = {}
SITEMAP_PATHS: list[str] = []
ROBOTS = {"status": 200, "text": "User-agent: *\nDisallow: /private/\n"}
#: on_commit callbacks that ran (must stay empty: check requests are rolled back)
COMMITTED: list[str] = []


def default_title(path: str) -> str:
    return f"A distinct page title for {path}"


def default_description(path: str) -> str:
    return f"A distinct description of the page at {path}, long enough to pass the length rule."


def render(path: str, spec: Spec) -> str:
    if spec.raw is not None:
        return spec.raw
    head = []
    titles = spec.titles or ((spec.title if spec.title is not None else default_title(path)),)
    head += [f"<title>{title}</title>" for title in titles if title is not False]
    description = spec.description if spec.description is not None else default_description(path)
    if description:
        head.append(f'<meta name="description" content="{description}">')
    canonicals = spec.canonicals or ((f"https://{HOST}{path}" if spec.canonical == "self" else spec.canonical),)
    head += [f'<link rel="canonical" href="{href}">' for href in canonicals if href]
    if spec.robots:
        head.append(f'<meta name="robots" content="{spec.robots}">')
    head += [f'<link rel="alternate" hreflang="{code}" href="{href}">' for code, href in spec.hreflang]
    return f"<!doctype html><html><head>{''.join(head)}{spec.extra}</head><body><p>{spec.body}</p></body></html>"


def page(request):
    path = request.path
    spec = PAGES.get(path)
    if spec is None:
        return HttpResponse("<html><head><title>Not found</title></head></html>", status=404)
    if path == "/writes/":
        ProbeTick.objects.create(ticks=1)
        transaction.on_commit(lambda: COMMITTED.append(path))
        send_mail("subject", "body", "from@example.com", ["to@example.com"])
    if path == "/boom/":
        raise RuntimeError("view failed")
    response = HttpResponse(render(path, spec), status=spec.status, content_type=spec.content_type)
    for name, value in spec.headers.items():
        response[name] = value
    return response


def robots_txt(request):
    return HttpResponse(ROBOTS["text"], status=ROBOTS["status"], content_type="text/plain")


class PathSitemap(Sitemap):
    """Lists ``SITEMAP_PATHS``."""

    def items(self):
        return list(SITEMAP_PATHS)

    def location(self, item):
        return item


def extra_paths():
    """A custom URL source (``CHECKS["URL_SOURCES"]``)."""
    return [path for path in PAGES if path not in SITEMAP_PATHS]


def writing_source():
    ProbeTick.objects.create(ticks=2)
    return ["/"]


urlpatterns = [
    re_path(r"^robots\.txt$", robots_txt),
    re_path(r"^.*$", page),
]
