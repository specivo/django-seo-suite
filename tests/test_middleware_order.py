"""The middleware order documented on the installation page, run end to end.

``DOCUMENTED_MIDDLEWARE`` is the list from the "Middleware order" section of the
installation docs, entry for entry: Django's cache middleware around everything,
``RobotsTagMiddleware`` (X-Robots-Tag and the indexing guard) above everything that
answers on its own, WhiteNoise, ``RedirectMiddleware`` (redirects and the 404 log)
above ``LocaleMiddleware`` and ``CommonMiddleware``, then Django's usual stack.

WhiteNoise is not a test dependency. When it is not installed, a stand-in that
answers ``STATIC_URL`` files before the view, as WhiteNoise does, takes its place
in the same slot.
"""

from importlib.util import find_spec

import pytest
from django.apps import apps as _apps
from django.conf import settings
from django.core import checks
from django.core.cache import cache
from django.http import HttpResponse
from django.test import Client, override_settings

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

from seo_suite.contrib.redirects import hits, lookup, notfound  # noqa: E402
from seo_suite.contrib.redirects.models import NotFoundPath, Redirect  # noqa: E402
from tests import middleware_order_urls  # noqa: E402

# The 404 log writes in autocommit (after commit inside a transaction).
pytestmark = pytest.mark.django_db(transaction=True)

WHITENOISE = "whitenoise.middleware.WhiteNoiseMiddleware"
HAS_WHITENOISE = find_spec("whitenoise") is not None
STAND_IN = "tests.test_middleware_order.StaticFilesStandIn"

DOCUMENTED_MIDDLEWARE = [
    "django.middleware.cache.UpdateCacheMiddleware",
    "seo_suite.middleware.RobotsTagMiddleware",
    "django.middleware.security.SecurityMiddleware",
    WHITENOISE,
    "seo_suite.contrib.redirects.middleware.RedirectMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.middleware.cache.FetchFromCacheMiddleware",
]

GUARD = "noindex, nofollow"
CSS = b"body { color: black; }\n"


class StaticFilesStandIn:
    """Answers ``STATIC_URL`` files from ``STATIC_ROOT`` before the view, as WhiteNoise does."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        prefix = settings.STATIC_URL
        if prefix.startswith("/") and request.path.startswith(prefix):
            from pathlib import Path

            file = Path(settings.STATIC_ROOT) / request.path[len(prefix) :]
            if file.is_file():
                return HttpResponse(file.read_bytes(), content_type="text/css")
        return self.get_response(request)


def _middleware():
    if HAS_WHITENOISE:
        return list(DOCUMENTED_MIDDLEWARE)
    return [STAND_IN if entry == WHITENOISE else entry for entry in DOCUMENTED_MIDDLEWARE]


@pytest.fixture
def stack(tmp_path):
    """The documented order with a static file, the test URLconf and an empty cache."""
    (tmp_path / "app.css").write_bytes(CSS)
    middleware_order_urls.CALLS["page"] = 0
    cache.clear()
    lookup.reset_regex_memo()
    hits.reset()
    notfound.reset()
    with override_settings(
        MIDDLEWARE=_middleware(),
        ROOT_URLCONF="tests.middleware_order_urls",
        STATIC_URL="/static/",
        STATIC_ROOT=str(tmp_path),
        APPEND_SLASH=True,
        CACHE_MIDDLEWARE_SECONDS=60,
        CACHE_MIDDLEWARE_KEY_PREFIX="middleware-order",
    ):
        yield
    cache.clear()
    notfound.reset()


def seo_suite(**extra):
    return override_settings(SEO_SUITE={**settings.SEO_SUITE, **extra})


def test_documented_list_has_the_order_the_docs_explain():
    position = {name: index for index, name in enumerate(DOCUMENTED_MIDDLEWARE)}
    robots = position["seo_suite.middleware.RobotsTagMiddleware"]
    redirects = position["seo_suite.contrib.redirects.middleware.RedirectMiddleware"]
    assert position["django.middleware.cache.UpdateCacheMiddleware"] == 0
    assert position["django.middleware.cache.FetchFromCacheMiddleware"] == len(DOCUMENTED_MIDDLEWARE) - 1
    assert robots < position[WHITENOISE] < redirects
    assert redirects < position["django.middleware.locale.LocaleMiddleware"]
    assert redirects < position["django.middleware.common.CommonMiddleware"]
    assert (
        position["django.contrib.sessions.middleware.SessionMiddleware"]
        < position["django.middleware.locale.LocaleMiddleware"]
        < position["django.middleware.common.CommonMiddleware"]
    )


def test_no_middleware_check_fires(stack):
    with seo_suite(INDEXING_GUARD=True, NOT_FOUND_LOG=True, ROBOTS_HEADER_FROM_METADATA=True):
        ids = {message.id for message in checks.run_checks(tags=["seo_suite"])}
    assert not ids & {"seo_suite.W020", "seo_suite.W021", "seo_suite.W032", "seo_suite.W036"}


class TestGuardOnEveryResponse:
    """The indexing guard reaches responses that every other middleware in the stack returns."""

    @pytest.fixture(autouse=True)
    def _guard(self, stack):
        Redirect.objects.create(source="/old", target="/page/")
        with seo_suite(INDEXING_GUARD=True, NOT_FOUND_LOG=True):
            yield

    def test_page(self):
        response = Client().get("/page/")
        assert response.status_code == 200
        assert response["X-Robots-Tag"] == GUARD

    def test_static_file_answered_before_the_view(self):
        response = Client().get("/static/app.css")
        assert response.status_code == 200
        assert b"".join(response) == CSS
        assert response["X-Robots-Tag"] == GUARD

    def test_redirect_rule(self):
        response = Client().get("/old")
        assert (response.status_code, response["Location"]) == (301, "/page/")
        assert response["X-Robots-Tag"] == GUARD

    def test_locale_and_append_slash_redirects(self):
        assert Client().get("/about/")["X-Robots-Tag"] == GUARD
        assert Client().get("/needs-slash")["X-Robots-Tag"] == GUARD

    def test_404(self):
        response = Client().get("/missing/")
        assert response.status_code == 404
        assert response["X-Robots-Tag"] == GUARD

    def test_cache_hit_keeps_one_header(self):
        client = Client()
        first = client.get("/page/")
        second = client.get("/page/")
        assert middleware_order_urls.CALLS["page"] == 1, "the second request must be a cache hit"
        assert first["X-Robots-Tag"] == second["X-Robots-Tag"] == GUARD
        assert second.headers.get("X-Robots-Tag").count("noindex") == 1


class TestHeaderRules:
    """Path rules reach static files and cached pages; the stored page keeps its header."""

    @pytest.fixture(autouse=True)
    def _rules(self, stack):
        rules = [{"pattern": r"^/static/", "robots": "noindex"}, {"pattern": r"^/page/", "robots": "noarchive"}]
        with seo_suite(ROBOTS_HEADER_RULES=rules):
            yield

    def test_static_file(self):
        assert Client().get("/static/app.css")["X-Robots-Tag"] == "noindex"

    def test_page_and_its_cache_hit(self):
        client = Client()
        assert client.get("/page/")["X-Robots-Tag"] == "noarchive"
        assert client.get("/page/")["X-Robots-Tag"] == "noarchive"
        assert middleware_order_urls.CALLS["page"] == 1

    def test_other_paths_untouched(self):
        assert "X-Robots-Tag" not in Client().get("/missing/")


class TestRedirectsAndNotFoundLog:
    """Django's own redirects win over rules; real 404s are logged once; cached pages are not 404s."""

    @pytest.fixture(autouse=True)
    def _log(self, stack):
        with seo_suite(NOT_FOUND_LOG=True):
            yield

    def test_locale_redirect_wins_over_a_rule(self):
        Redirect.objects.create(source="/about/", target="/elsewhere/")
        response = Client().get("/about/")
        assert response.status_code == 302
        assert response["Location"] == "/en/about/"

    def test_append_slash_wins_over_a_rule(self):
        Redirect.objects.create(source="/needs-slash", target="/elsewhere/")
        response = Client().get("/needs-slash")
        assert response.status_code == 301
        assert response["Location"] == "/needs-slash/"

    def test_rule_answers_a_404(self):
        Redirect.objects.create(source="/old", target="/page/")
        response = Client().get("/old")
        assert (response.status_code, response["Location"]) == (301, "/page/")
        assert not NotFoundPath.objects.exists()

    def test_404_is_logged_and_static_and_cached_pages_are_not(self):
        client = Client()
        assert client.get("/missing/").status_code == 404
        assert client.get("/missing/").status_code == 404
        assert client.get("/static/app.css").status_code == 200
        assert client.get("/page/").status_code == 200
        assert client.get("/page/").status_code == 200
        # Repeat hits of one path are counted in memory first; only the paths matter here.
        assert list(NotFoundPath.objects.values_list("path", flat=True)) == ["/missing"]
