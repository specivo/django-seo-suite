"""A small project of its own, run with or without the package installed.

Usage: ``python plain_site.py with|without <sqlite file>``. Prints JSON with the
applied ``seo_suite*`` migrations, the system check errors, and the
responses of the project's own views.

"with" adds ``seo_suite`` and its contrib apps to ``INSTALLED_APPS`` and nothing
else: no ``{% seo_head %}``, no context processor, no middleware, no URL include.
Both runs apply every migration to a new SQLite file. The test compares the two
outputs (``tests/test_install_changes_nothing.py``).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import django  # noqa: E402
from django.conf import settings  # noqa: E402

PACKAGE_APPS = [
    "seo_suite",
    "seo_suite.contrib.seopath",
    "seo_suite.contrib.seoobject",
    "seo_suite.contrib.redirects",
]


def configure(mode: str, database: str) -> None:
    installed = [
        "django.contrib.admin",
        "django.contrib.auth",
        "django.contrib.contenttypes",
        "django.contrib.sessions",
        "django.contrib.messages",
        "django.contrib.sitemaps",
    ]
    if mode == "with":
        installed += PACKAGE_APPS
    settings.configure(
        DEBUG=False,
        SECRET_KEY="plain-site-secret",
        ALLOWED_HOSTS=["testserver"],
        INSTALLED_APPS=installed,
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": database}},
        MIDDLEWARE=[
            "django.middleware.security.SecurityMiddleware",
            "django.contrib.sessions.middleware.SessionMiddleware",
            "django.middleware.common.CommonMiddleware",
            "django.middleware.csrf.CsrfViewMiddleware",
            "django.contrib.auth.middleware.AuthenticationMiddleware",
            "django.contrib.messages.middleware.MessageMiddleware",
            "django.middleware.clickjacking.XFrameOptionsMiddleware",
        ],
        ROOT_URLCONF="__main__",
        TEMPLATES=[
            {
                "BACKEND": "django.template.backends.django.DjangoTemplates",
                "DIRS": [],
                "APP_DIRS": True,
                "OPTIONS": {
                    "context_processors": [
                        "django.template.context_processors.request",
                        "django.contrib.auth.context_processors.auth",
                        "django.contrib.messages.context_processors.messages",
                    ],
                },
            }
        ],
        USE_TZ=True,
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    )
    django.setup()


# --- the project's own views and URLs (built after setup) ---------------------------

urlpatterns: list = []

PAGE = (
    "<!DOCTYPE html>\n<html><head><title>Home</title>"
    '<meta name="description" content="The site\'s own description.">'
    '<meta name="robots" content="index,follow">'
    '<link rel="canonical" href="https://example.com/">'
    "</head><body>{{ request.path }} {{ user.is_authenticated }}</body></html>\n"
)


def build_urls() -> None:
    from django.contrib import admin
    from django.contrib.sitemaps import Sitemap
    from django.contrib.sitemaps import views as sitemap_views
    from django.http import HttpResponse, JsonResponse
    from django.template import engines
    from django.urls import path
    from django.views.generic import RedirectView

    def home(request):
        return HttpResponse(engines["django"].from_string(PAGE).render({}, request))

    def robots(request):
        return HttpResponse("User-agent: *\nDisallow: /private/\n", content_type="text/plain")

    def api(request):
        return JsonResponse({"ok": True, "items": [1, 2]})

    class StaticSitemap(Sitemap):
        def items(self):
            return ["/", "/about/"]

        def location(self, item):
            return item

    sitemaps = {"static": StaticSitemap}
    urlpatterns.extend(
        [
            path("", home),
            path("about/", home),
            path("robots.txt", robots),
            path("api/", api),
            path("old/", RedirectView.as_view(url="/about/", permanent=True)),
            path("sitemap.xml", sitemap_views.sitemap, {"sitemaps": sitemaps}),
            path("admin/", admin.site.urls),
        ]
    )


PATHS = ["/", "/about/", "/about", "/missing/", "/robots.txt", "/api/", "/old/", "/sitemap.xml", "/admin/login/"]


def main(mode: str, database: str) -> None:
    configure(mode, database)
    build_urls()

    from django.core.management import call_command
    from django.db.migrations.recorder import MigrationRecorder
    from django.test import Client

    from tests.install_changes_nothing.normalise import normalise

    call_command("migrate", verbosity=0, interactive=False)
    migrated = sorted(
        f"{app}.{name}"
        for app, name in MigrationRecorder.Migration.objects.values_list("app", "name")
        if app.startswith("seo_suite")
    )
    client = Client()
    responses = {}
    for url in PATHS:
        response = client.get(url)
        responses[url] = normalise(
            {
                "status": response.status_code,
                "headers": sorted([key, value] for key, value in response.items()),
                "body": response.content.decode("utf-8"),
            }
        )
    from django.core import checks

    messages = sorted(
        f"{message.id}: {message.msg}" for message in checks.run_checks() if message.is_serious(checks.ERROR)
    )
    json.dump({"migrated": migrated, "checks": messages, "responses": responses}, sys.stdout)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
