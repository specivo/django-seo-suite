"""A representative set of pages, built only from APIs that 0.4.0 already had.

This module is the ``ROOT_URLCONF`` of the comparison and also builds its data.
It must keep working on 0.4.0 unchanged: ``capture.py`` is copied into a 0.4.0
checkout to record ``baseline/``. Change a case and the baseline must be
recorded again (see ``capture.py``).

Pages:

* a model page per kind (``Product``: every ``seo_*`` column; ``Post``:
  ``Article`` JSON-LD), a view page (``SeoViewMixin``, every metadata field), a
  path-rule page (``SeoPath`` with every column);
* pages whose stored robots value has an odd form (order, case, ``NOODP``,
  unknown tokens, separators), from a model column and from a path rule;
* a 404 rendered with ``{% seo_head %}``;
* robots.txt without and with a stored version;
* Django's own sitemap views with ``SeoSitemap`` sections (the only way to
  serve one in 0.4.0): the index and every page, out-of-range pages, lastmod
  in every form, noindex, cross-host and duplicate canonicals, i18n;
* plain pages that use nothing from the package.

Every value is fixed (no ``now()``, no primary key in a URL), so the responses
are reproducible on every database.
"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass
from typing import Any

import django.contrib.sitemaps
from django.apps import apps
from django.conf.urls.i18n import i18n_patterns
from django.contrib.sitemaps import views as sitemap_views
from django.http import HttpResponse
from django.template import engines
from django.urls import include, path, reverse
from django.views.generic import TemplateView

from seo_suite.context import attach_seo
from seo_suite.metadata import HreflangAlt, SeoMetadata
from seo_suite.providers.view_mixin import SeoViewMixin
from seo_suite.sitemaps import SeoSitemap
from tests.testapp.models import Author, Page, Post, Product

UTC = dt.timezone.utc

# --- settings the comparison runs under (the 0.4.0 test settings) ---------------

#: ``MIDDLEWARE`` of the 0.4.0 test settings.
MIDDLEWARE_040 = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]

#: ``SEO_SUITE`` of the 0.4.0 test settings.
SEO_SUITE_040 = {
    "DEFAULTS": {
        "title_suffix": " | Example",
        "robots": "index,follow",
    },
}

#: The 0.4.0 test templates plus Django's sitemap templates (``django.contrib.sitemaps``
#: is not in the test project's ``INSTALLED_APPS``).
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [os.path.join(os.path.dirname(django.contrib.sitemaps.__file__), "templates")],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "seo_suite.context.seo",
            ],
        },
    }
]


def settings_overrides(middleware=None) -> dict:
    """``override_settings`` keyword arguments for the comparison."""
    return {
        "ROOT_URLCONF": __name__,
        "MIDDLEWARE": list(middleware if middleware is not None else MIDDLEWARE_040),
        "TEMPLATES": TEMPLATES,
        "SEO_SUITE": SEO_SUITE_040,
        "DEBUG": False,
        "ALLOWED_HOSTS": ["testserver"],
    }


def variant() -> str:
    """The test variant, from the installed apps: ``default``, ``sites``, ``no_contrib`` or ``pro``."""
    if apps.is_installed("tests.fakepro"):
        return "pro"
    if apps.is_installed("django.contrib.sites"):
        return "sites"
    if not apps.is_installed("seo_suite.contrib.seopath"):
        return "no_contrib"
    return "default"


def has_path_rules() -> bool:
    return apps.is_installed("seo_suite.contrib.seopath")


# --- templates -------------------------------------------------------------------

PAGE_TEMPLATE = (
    "<!DOCTYPE html>\n<html><head>{% load seo_suite %}{% seo_head %}</head><body><h1>{{ heading }}</h1></body></html>\n"
)
PLAIN_TEMPLATE = "<!DOCTYPE html>\n<html><head><title>Plain</title></head><body>{{ request.path }}</body></html>\n"


def _render(source: str, request, context: dict | None = None, status: int = 200) -> HttpResponse:
    template = engines["django"].from_string(source)
    return HttpResponse(template.render(context or {}, request), status=status)


# --- views ---------------------------------------------------------------------


def product_view(request, name):
    product = Product.objects.get(name=name)
    attach_seo(request, obj=product)
    return _render(PAGE_TEMPLATE, request, {"heading": product.name})


def post_view(request, slug):
    post = Post.objects.select_related("author").get(slug=slug)
    attach_seo(request, obj=post)
    return _render(PAGE_TEMPLATE, request, {"heading": post.title})


def page_view(request, slug):
    page = Page.objects.get(slug=slug)
    attach_seo(request, obj=page)
    return _render(PAGE_TEMPLATE, request, {"heading": page.title})


def path_rule_view(request):
    """No object and no mixin: the ``seo`` context processor resolves the path rules."""
    return _render(PAGE_TEMPLATE, request, {"heading": "path rule"})


class FullView(SeoViewMixin, TemplateView):
    """A view page that sets every metadata field."""

    seo_title = "View page"
    seo_title_suffix = " — View"
    seo_h1 = "View heading"
    seo_description = "A view with every field & a <tag>."
    seo_keywords = "view, fields"
    seo_robots = "noarchive,max-snippet:120"
    seo_canonical = "/view/"
    seo_og_image = "/media/view.png"
    seo_schema_profiles = ["WebPage"]

    def get_seo_metadata(self, context=None):
        base = super().get_seo_metadata(context)
        extra = SeoMetadata.partial(
            hreflang=[HreflangAlt("en", "/en/view/"), HreflangAlt("x-default", "/view/")],
            og={"type": "article", "site_name": "Example", "locale": "en_US"},
            twitter={"card": "summary_large_image", "site": "@example"},
            jsonld=[{"@context": "https://schema.org", "@type": "Thing", "name": "View page"}],
            extra_head=['<link rel="preconnect" href="https://cdn.example">'],
        )
        return SeoMetadata.merge(base, extra)

    def render_to_response(self, context, **response_kwargs):
        context["heading"] = "view"
        return _render(PAGE_TEMPLATE, self.request, context)


def not_found(request, exception=None):
    return _render(PAGE_TEMPLATE, request, {"heading": "not found"}, status=404)


def plain_text(request):
    return HttpResponse("plain text\n", content_type="text/plain")


def plain_page(request):
    return _render(PLAIN_TEMPLATE, request)


def i18n_item(request, slug):
    return HttpResponse(slug)


# --- sitemaps ------------------------------------------------------------------


@dataclass
class Item:
    """A non-model sitemap item (``items()`` may return any list)."""

    slug: str
    updated_at: Any = None
    i18n: bool = False
    robots: str | None = None
    canonical: str | None = None

    def get_seo_metadata(self, context=None):
        kwargs = {"robots": self.robots, "canonical_url": self.canonical}
        return SeoMetadata.partial(**{key: value for key, value in kwargs.items() if value is not None})

    def get_absolute_url(self):
        if self.i18n:
            return reverse("install-i18n-item", args=[self.slug])
        return f"/items/{self.slug}/"


class ProductSitemap(SeoSitemap):
    """Paged (an explicit ``limit``), with noindex, duplicate and non-ASCII canonicals."""

    limit = 3

    def items(self):
        return Product.objects.filter(name__startswith="sm-").order_by("name")


class PageSitemap(SeoSitemap):
    """The package defaults: no ``limit``, no options."""

    def items(self):
        return Page.objects.order_by("slug")


class DatedSitemap(SeoSitemap):
    """Every item has a ``lastmod`` datetime, one of them in the future."""

    def items(self):
        return [
            Item("datetime", dt.datetime(2024, 5, 1, 12, 30, tzinfo=UTC)),
            Item("future", dt.datetime(2999, 1, 1, tzinfo=UTC)),
        ]


class DateSitemap(SeoSitemap):
    """``lastmod`` values that are dates, not datetimes."""

    def items(self):
        return [Item("date", dt.date(2024, 6, 1)), Item("later-date", dt.date(2024, 7, 2))]


class PartialSitemap(SeoSitemap):
    """Only some items have a ``lastmod``."""

    def items(self):
        return [Item("with-date", dt.datetime(2024, 3, 1, 8, 0, tzinfo=UTC)), Item("without-date")]


class CanonicalSitemap(SeoSitemap):
    """Items whose own metadata sets the canonical: same host, another host, a path."""

    def items(self):
        return [
            Item("same-host", canonical="http://testserver/items/elsewhere/"),
            Item("other-host", canonical="https://other.example/items/other-host/"),
            Item("path-only", canonical="/items/moved/"),
            Item("noindex", robots="noindex"),
        ]


class I18nSitemap(SeoSitemap):
    i18n = True
    alternates = True
    x_default = True

    def items(self):
        return [Item("first", i18n=True), Item("second", i18n=True)]


SITEMAPS = {
    "products": ProductSitemap,
    "pages": PageSitemap,
    "dated": DatedSitemap,
    "dates": DateSitemap,
    "partial": PartialSitemap,
    "canonical": CanonicalSitemap,
    "i18n": I18nSitemap,
}

# --- URLs ----------------------------------------------------------------------

handler404 = not_found

urlpatterns = [
    path("", include("seo_suite.urls")),  # robots.txt
    path("products/<str:name>/", product_view),
    path("posts/<slug:slug>/", post_view),
    path("pages/<slug:slug>/", page_view),
    path("view/", FullView.as_view()),
    path("path-rule/", path_rule_view),
    path("path-rule/odd/", path_rule_view),
    path("plain/", plain_text),
    path("plain-page/", plain_page),
    path(
        "sitemap.xml",
        sitemap_views.index,
        {"sitemaps": SITEMAPS, "sitemap_url_name": "install-sitemap-section"},
    ),
    path("sitemap-<section>.xml", sitemap_views.sitemap, {"sitemaps": SITEMAPS}, name="install-sitemap-section"),
]
urlpatterns += i18n_patterns(path("item/<slug:slug>/", i18n_item, name="install-i18n-item"))

# --- data ------------------------------------------------------------------------

#: Stored robots values in odd forms, keyed by product name (``/products/<name>/``).
ODD_ROBOTS = {
    "robots-upper": "NOINDEX,NOFOLLOW",
    "robots-order": "follow,index",
    "robots-legacy": "noodp,noydir",
    "robots-mixed": "index, follow, NOODP",
    "robots-unknown": "noindex,unknown-token",
    "robots-spaces": "  noarchive ,nosnippet  ",
    "robots-values": "max-snippet:50,max-image-preview:large,max-video-preview:-1",
    "robots-none": "none",
    "robots-all": "all",
    "robots-unavailable": "unavailable_after: 2030-01-01",
    "robots-semicolon": "index;follow",
    "robots-empty-items": "noindex,,follow,",
}

#: ``SeoSitemap`` items of ``ProductSitemap`` (``seo_robots``, ``seo_canonical``).
SITEMAP_PRODUCTS = {
    "sm-a": ("", "/products/a/"),
    "sm-b": ("noindex", "/products/b/"),
    "sm-d": ("NOINDEX,follow", "/products/d/"),
    "sm-e": ("", "/products/café/"),
    "sm-f": ("", "/products/a/"),
    "sm-g": ("none", "/products/g/"),
    "sm-h": ("", "/products/h/?ref=x"),
    "sm-i": ("", "/products/i/"),
}


def build_data() -> None:
    """Create the rows every case reads (no robots.txt version: a case adds it)."""
    Product.objects.create(
        name="full",
        seo_title="Full product",
        seo_description='Every column set, with "quotes" & <brackets>.',
        seo_keywords="product, full",
        seo_robots="index,follow,max-image-preview:large",
        seo_canonical="/products/full/",
        seo_og_image="/media/full.png",
    )
    for name, robots in ODD_ROBOTS.items():
        Product.objects.create(name=name, seo_robots=robots, seo_canonical=f"/products/{name}/")
    for name, (robots, canonical) in SITEMAP_PRODUCTS.items():
        Product.objects.create(name=name, seo_robots=robots, seo_canonical=canonical)
    author = Author.objects.create(name="Ada Writer")
    Post.objects.create(title="A post", slug="a-post", author=author)
    Page.objects.create(title="About", description="About us.", slug="about")
    Page.objects.create(title="Contact", description="", slug="contact")
    if has_path_rules():
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(
            path="/path-rule/",
            title="Path rule page",
            description="Set by a path rule.",
            keywords="path, rule",
            robots="index,follow,max-snippet:-1",
            canonical="https://example.com/path-rule/",
            og_image="https://cdn.example/path.png",
            extra_jsonld=[{"@context": "https://schema.org", "@type": "Thing", "name": "Path rule"}],
        )
        SeoPath.objects.create(path="/path-rule/odd/", robots="Index,NoFollow,noydir")


def add_robots_version() -> None:
    from seo_suite.models import RobotsTxt

    RobotsTxt(content="User-agent: *\nDisallow: /private/\n\nUser-agent: GPTBot\nDisallow: /", is_active=True).save()


@dataclass(frozen=True)
class Case:
    name: str
    path: str
    setup: Any = None
    needs_path_rules: bool = False


CASES = [
    Case("model-product-full", "/products/full/"),
    Case("model-post-jsonld", "/posts/a-post/"),
    Case("model-page", "/pages/about/"),
    Case("view-every-field", "/view/"),
    Case("path-rule-every-field", "/path-rule/", needs_path_rules=True),
    Case("path-rule-odd-robots", "/path-rule/odd/", needs_path_rules=True),
    *(Case(f"odd-{name}", f"/products/{name}/") for name in ODD_ROBOTS),
    Case("not-found", "/no/such/page/"),
    Case("robots-txt-fallback", "/robots.txt"),
    Case("robots-txt-stored", "/robots.txt", setup=add_robots_version),
    Case("sitemap-index", "/sitemap.xml"),
    Case("sitemap-products-p1", "/sitemap-products.xml"),
    Case("sitemap-products-p2", "/sitemap-products.xml?p=2"),
    Case("sitemap-products-p3", "/sitemap-products.xml?p=3"),
    Case("sitemap-products-p99", "/sitemap-products.xml?p=99"),
    Case("sitemap-products-p-text", "/sitemap-products.xml?p=x"),
    Case("sitemap-pages", "/sitemap-pages.xml"),
    Case("sitemap-dated", "/sitemap-dated.xml"),
    Case("sitemap-dates", "/sitemap-dates.xml"),
    Case("sitemap-partial", "/sitemap-partial.xml"),
    Case("sitemap-canonical", "/sitemap-canonical.xml"),
    Case("sitemap-i18n", "/sitemap-i18n.xml"),
    Case("sitemap-unknown-section", "/sitemap-nope.xml"),
    Case("plain-text", "/plain/"),
    Case("plain-page", "/plain-page/"),
]


def active_cases() -> list[Case]:
    return [case for case in CASES if has_path_rules() or not case.needs_path_rules]


def record(response) -> dict:
    """Status, headers and body of a test-client response."""
    return {
        "status": response.status_code,
        "headers": sorted([key, value] for key, value in response.items()),
        "body": response.content.decode("utf-8"),
    }
