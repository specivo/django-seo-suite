"""URLconf of the adoption tests (seo_snapshot, seo_compare, seo_pin): pages with known SEO output."""

from django.core.mail import send_mail
from django.db import transaction
from django.http import (
    Http404,
    HttpResponse,
    HttpResponsePermanentRedirect,
    HttpResponseRedirect,
    StreamingHttpResponse,
)
from django.template import engines
from django.urls import path

from tests.testapp.models import Article, ProbeTick

PAGE = """<!doctype html><html><head><title>{title}</title>
<meta name="description" content="{description}">{extra}
</head><body><nav><a href="/">Home</a></nav><main><h1>{h1}</h1><p>{body}</p>
<a href="/articles/other/">other</a></main><footer>Footer text</footer></body></html>"""

#: Calls ``on_commit`` callbacks ran (should stay empty: snapshot requests are rolled back).
COMMITTED: list[str] = []


def page(title, description="", h1="", extra="", body="Some words in the main content of the page."):
    return HttpResponse(PAGE.format(title=title, description=description, h1=h1 or title, extra=extra, body=body))


def home(request):
    return page("Home", "The home page", extra='<link rel="canonical" href="https://www.example.com/">')


def article(request, slug):
    try:
        item = Article.objects.get(slug=slug)
    except Article.DoesNotExist:
        raise Http404("no article") from None
    return page(item.title, f"About {item.title}", extra=f'<link rel="canonical" href="/articles/{slug}/">')


def writes(request):
    """A GET view with side effects: a row, an on_commit callback and an e-mail."""
    ProbeTick.objects.create(ticks=7)
    transaction.on_commit(lambda: COMMITTED.append(request.path))
    send_mail("subject", "body", "from@example.com", ["to@example.com"])
    return page("Writes")


def noindex(request):
    response = page("Hidden", extra='<meta name="robots" content="noindex">')
    response["X-Robots-Tag"] = "googlebot: nofollow"
    return response


def redirect(request):
    return HttpResponsePermanentRedirect("/articles/first/")


def offsite(request):
    return HttpResponseRedirect("https://elsewhere.example/landing/")


def boom(request):
    raise RuntimeError("view failed")


def stream(request):
    return StreamingHttpResponse(
        iter(["<html><head><title>Streamed</title></head>", "<body><h1>S</h1>", "x" * 1000, "</body></html>"]),
        content_type="text/html; charset=utf-8",
    )


def closes_connection(request):
    """What ``connection.close()`` does to a server database inside ``atomic()`` (in-memory SQLite ignores it)."""
    from django.db import connection

    connection.closed_in_transaction = True
    return page("Closed")


def ua(request):
    return page(request.META.get("HTTP_USER_AGENT", ""))


def robots_txt(request):
    return HttpResponse("User-agent: *\nDisallow: /private/\n", content_type="text/plain")


def seo(request, slug):
    """A page whose head comes from the package (path rules apply here)."""
    template = engines["django"].from_string(
        "{% load seo_suite %}<html><head>{% seo_head %}</head><body></body></html>"
    )
    return HttpResponse(template.render({}, request))


urlpatterns = [
    path("", home),
    path("articles/<slug:slug>/", article, name="adoption-article"),
    path("writes/", writes),
    path("noindex/", noindex),
    path("redirect/", redirect),
    path("offsite/", offsite),
    path("boom/", boom),
    path("stream/", stream),
    path("robots.txt", robots_txt),
    path("ua/", ua),
    path("close/", closes_connection),
    path("seo/<slug:slug>/", seo),
]
