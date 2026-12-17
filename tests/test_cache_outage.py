"""A cache outage is logged, not raised, on the write path and on the read path.

Invalidation runs on commit, after the data is written. If the cache backend
fails then, raising would make a save that succeeded look like it failed.

While a page renders, a cache error is logged (at most once per interval) and
the request is served uncached, with the same queries as ``CACHE_TTL = 0``.
"""

import logging

import pytest
from django.apps import apps
from django.core.cache.backends.base import BaseCache
from django.core.cache.backends.locmem import LocMemCache
from django.db import connection, transaction
from django.http import HttpResponse
from django.template import RequestContext, Template
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from django.views.generic import DetailView

from seo_suite import cache as cache_module
from seo_suite.cache import backend as cache_backend
from seo_suite.cache import invalidation as cache_invalidation
from seo_suite.models import RobotsTxt
from seo_suite.providers import Context
from seo_suite.providers.view_mixin import SeoViewMixin
from seo_suite.resolver import get_resolver
from tests.testapp.models import Page, Restaurant


class BrokenCache(BaseCache):
    """A cache backend whose server is down: every call raises."""

    def __init__(self, location, params):
        super().__init__(params)

    def _down(self, *args, **kwargs):
        raise ConnectionError("cache server is down")

    add = get = set = delete = incr = touch = clear = has_key = _down


BROKEN = {
    "CACHES": {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "broken": {"BACKEND": "tests.test_cache_outage.BrokenCache"},
    },
    "SEO_SUITE": {"CACHE_TTL": 300, "CACHE_BACKEND": "broken"},
}


def _logged_failure(caplog) -> bool:
    return any(
        record.name == "seo_suite" and record.levelno == logging.ERROR and "cache invalidation failed" in record.message
        for record in caplog.records
    )


@pytest.fixture
def broken_cache():
    with override_settings(**BROKEN):
        yield


@pytest.mark.django_db
@pytest.mark.usefixtures("broken_cache")
class TestOutageOnCommitCallbacks:
    def test_a_save_succeeds_and_the_failure_is_logged(self, django_capture_on_commit_callbacks, caplog):
        page = Page.objects.create(title="T", slug="outage-save")
        page.title = "U"
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            page.save()
        assert callbacks  # the bump was scheduled and ran
        assert Page.objects.get(pk=page.pk).title == "U"
        assert _logged_failure(caplog)

    def test_a_delete_succeeds(self, django_capture_on_commit_callbacks, caplog):
        restaurant = Restaurant.objects.create(title="T")
        with django_capture_on_commit_callbacks(execute=True):
            restaurant.delete()
        assert not Restaurant.objects.exists()
        assert _logged_failure(caplog)

    @pytest.mark.parametrize(
        "call",
        [
            lambda: cache_module.invalidate("testapp.page", 1),
            lambda: cache_module.invalidate_paths(),
            lambda: cache_module.invalidate_robots(1),
        ],
        ids=["object", "paths", "robots"],
    )
    def test_every_counter_bump_is_isolated(self, call, django_capture_on_commit_callbacks, caplog):
        with django_capture_on_commit_callbacks(execute=True):
            call()
        assert _logged_failure(caplog)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("broken_cache")
class TestOutageAfterARealCommit:
    def test_atomic_block_exits_cleanly(self, caplog):
        with transaction.atomic():
            page = Page.objects.create(title="T", slug="outage-commit")
        assert Page.objects.filter(pk=page.pk).exists()
        assert _logged_failure(caplog)

    def test_outside_a_transaction_the_save_does_not_raise(self, caplog):
        Page.objects.create(title="T", slug="outage-autocommit")  # on_commit runs the bump immediately
        assert _logged_failure(caplog)


@pytest.mark.django_db
class TestReceiverErrorsAreIsolated:
    def test_a_bug_while_collecting_identities_does_not_fail_the_save(self, monkeypatch, caplog):
        def boom(instance):
            raise RuntimeError("broken")

        monkeypatch.setattr(cache_invalidation, "_invalidation_identities", boom)
        page = Page.objects.create(title="T", slug="receiver-bug")
        assert Page.objects.filter(pk=page.pk).exists()
        assert "could not invalidate cached metadata" in caplog.text


# ---- the read path: a page renders while the cache server is down ------------------

HEAD = "{% load seo_suite %}<html><head>{% seo_head %}</head><body>page</body></html>"


class PageDetail(SeoViewMixin, DetailView):
    model = Page

    def render_to_response(self, context, **response_kwargs):
        return HttpResponse(Template(HEAD).render(RequestContext(self.request, context)))


def ruled_page(request):
    # No SeoViewMixin: ``seo`` comes from the context processor, metadata from a path rule.
    return HttpResponse(Template(HEAD).render(RequestContext(request, {})))


urlpatterns = [
    path("pages/<int:pk>/", PageDetail.as_view()),
    path("ruled/", ruled_page),
    path("", include("seo_suite.urls")),
]


class SetFailsCache(LocMemCache):
    """Reads work, every ``set`` raises: counters (``add``/``get``/``incr``) still work."""

    def set(self, *args, **kwargs):
        raise ConnectionError("cache server rejects writes")


class EntryGetFailsCache(LocMemCache):
    """Counters work; reading a cached entry (any key that is not a counter) raises."""

    def get(self, key, default=None, version=None):
        if not (key.endswith(":gen") or ":gen:" in key):
            raise ConnectionError("cache server times out")
        return super().get(key, default, version)


def _read_conf(alias: str) -> dict:
    return {
        "CACHES": {
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
            "broken": {"BACKEND": "tests.test_cache_outage.BrokenCache"},
            "set_fails": {"BACKEND": "tests.test_cache_outage.SetFailsCache", "LOCATION": "set-fails"},
            "entry_get_fails": {"BACKEND": "tests.test_cache_outage.EntryGetFailsCache", "LOCATION": "get-fails"},
        },
        "SEO_SUITE": {"CACHE_TTL": 300, "ROBOTS_CACHE_TTL": 300, "CACHE_BACKEND": alias},
    }


UNCACHED = {"SEO_SUITE": {"CACHE_TTL": 0, "ROBOTS_CACHE_TTL": 0}}

needs_seopath = pytest.mark.skipif(
    not apps.is_installed("seo_suite.contrib.seopath"), reason="seopath contrib app not installed"
)


def _logged_read_failure(caplog) -> bool:
    return any(
        record.name == "seo_suite"
        and record.levelno == logging.WARNING
        and "serving uncached" in record.getMessage()
        and record.exc_info is not None
        for record in caplog.records
    )


@pytest.fixture(autouse=True)
def _log_next_cache_error():
    cache_module._reset_cache_error_log()
    yield
    cache_module._reset_cache_error_log()


@pytest.fixture
def full_stack(settings):
    settings.ROOT_URLCONF = __name__


@pytest.fixture(params=["broken", "set_fails", "entry_get_fails"])
def down(request):
    """Settings for a cache that is down, rejects writes, or fails on entry reads only."""
    from django.core.cache import caches

    conf = _read_conf(request.param)
    yield conf
    if request.param != "broken":
        with override_settings(**conf):
            caches[request.param].clear()


@pytest.fixture
def page():
    return Page.objects.create(title="Outage page", description="Served while the cache is down", slug="outage")


@pytest.fixture
def path_rule():
    from seo_suite.contrib.seopath.models import SeoPath

    return SeoPath.objects.create(path="/ruled/", title="From the rule", description="Rule description")


@pytest.fixture
def robots():
    row = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /outage")
    row.activate()
    return row


def _get(url, conf):
    with override_settings(**conf):
        return Client().get(url)


def _query_count(url, conf) -> int:
    with override_settings(**conf):
        client = Client()
        client.get(url)  # warm per-process caches (e.g. the Site cache) so both modes start alike
        with CaptureQueriesContext(connection) as queries:
            assert client.get(url).status_code == 200
    return len(queries)


@pytest.mark.django_db
@pytest.mark.usefixtures("full_stack")
class TestReadPathOutage:
    def test_a_page_with_metadata_renders(self, page, down, caplog):
        resp = _get(f"/pages/{page.pk}/", down)
        assert resp.status_code == 200
        assert b"<title>Outage page" in resp.content
        assert b"Served while the cache is down" in resp.content
        assert _logged_read_failure(caplog)

    @needs_seopath
    def test_a_page_with_a_path_rule_renders(self, path_rule, down, caplog):
        resp = _get("/ruled/", down)
        assert resp.status_code == 200
        assert b"<title>From the rule" in resp.content
        assert b"Rule description" in resp.content
        assert _logged_read_failure(caplog)

    def test_robots_txt_is_served_from_the_database(self, robots, down, caplog):
        resp = _get("/robots.txt", down)
        assert resp.status_code == 200
        assert b"Disallow: /outage" in resp.content
        assert _logged_read_failure(caplog)

    def test_robots_txt_fallback_is_served(self, down, caplog):
        conf = {**down, "SEO_SUITE": {**down["SEO_SUITE"], "ROBOTS_TXT_FALLBACK": "User-agent: *"}}
        resp = _get("/robots.txt", conf)
        assert resp.status_code == 200
        assert resp.content.startswith(b"User-agent: *")


@pytest.mark.django_db
@pytest.mark.usefixtures("full_stack")
class TestReadPathOutageQueryCount:
    """With the cache down a request costs what it costs with the cache off, no more."""

    def test_page_with_metadata(self, page, down):
        url = f"/pages/{page.pk}/"
        assert _query_count(url, down) == _query_count(url, UNCACHED)

    @needs_seopath
    def test_page_with_a_path_rule(self, path_rule, down):
        assert _query_count("/ruled/", down) == _query_count("/ruled/", UNCACHED)

    def test_robots_txt(self, robots, down):
        assert _query_count("/robots.txt", down) == _query_count("/robots.txt", UNCACHED)


@pytest.mark.django_db
@pytest.mark.usefixtures("broken_cache")
class TestReadHelpersAreIsolated:
    """Each cache read and write the request path makes, called directly."""

    def _context(self, page):
        return Context(object=page, site_id=1, language="en", path=f"/pages/{page.pk}/")

    def test_make_key_returns_none(self, page, caplog):
        assert cache_module.make_key(self._context(page)) is None
        assert _logged_read_failure(caplog)

    def test_cache_get_is_a_miss(self, caplog):
        assert cache_module.cache_get("any") is None
        assert _logged_read_failure(caplog)

    def test_cache_set_does_not_raise(self, caplog):
        cache_module.cache_set("any", "value")
        assert _logged_read_failure(caplog)

    def test_path_rule_lookup_computes(self, caplog):
        assert cache_module.path_rule_lookup(1, "en", ["/x/"], lambda: "computed") == "computed"
        assert _logged_read_failure(caplog)

    def test_resolver_computes(self, page, caplog):
        finalized = get_resolver().resolve(self._context(page))
        assert finalized.title.startswith("Outage page")
        assert _logged_read_failure(caplog)

    def test_robots_body_computes(self, caplog):
        with override_settings(SEO_SUITE={**BROKEN["SEO_SUITE"], "ROBOTS_CACHE_TTL": 300}):
            assert cache_module.robots_body(1, lambda: "User-agent: *") == "User-agent: *"
        assert _logged_read_failure(caplog)


@pytest.mark.django_db
@pytest.mark.usefixtures("broken_cache")
class TestReadPathLogging:
    """One warning per interval per process, so a down cache does not flood the log."""

    @staticmethod
    def _warnings(caplog) -> int:
        return sum(1 for record in caplog.records if "serving uncached" in record.getMessage())

    def test_repeated_errors_are_logged_once_per_interval(self, caplog):
        for _ in range(5):
            cache_module.cache_get("any")
            cache_module.cache_set("any", "value")
        assert self._warnings(caplog) == 1

    def test_logged_again_after_the_interval(self, caplog, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(cache_backend.time, "monotonic", lambda: now[0])
        cache_module.cache_get("any")  # t=0: logged
        now[0] += cache_module.CACHE_ERROR_LOG_INTERVAL - 1
        cache_module.cache_get("any")  # still inside the interval: dropped
        assert self._warnings(caplog) == 1
        now[0] += 2
        cache_module.cache_get("any")  # interval over: logged again
        assert self._warnings(caplog) == 2

    def test_the_warning_carries_the_traceback(self, caplog):
        cache_module.cache_get("any")
        (record,) = [r for r in caplog.records if "serving uncached" in r.getMessage()]
        assert record.levelno == logging.WARNING
        assert record.exc_info[0] is ConnectionError


@pytest.mark.django_db
class TestRobotsBodyKey:
    CONF = {"ROBOTS_CACHE_TTL": 300}

    def test_a_version_activated_while_computing_does_not_cache_the_old_body(self):
        """The key is read before the database, so the old body lands under the old generation."""

        def compute_old_then_activate():
            cache_module._bump_counter(cache_module._robots_gen_key())  # a new version commits meanwhile
            return "old body"

        with override_settings(SEO_SUITE=self.CONF):
            assert cache_module.robots_body(1, compute_old_then_activate) == "old body"
            assert cache_module.robots_body(1, lambda: "new body") == "new body"
            assert cache_module.robots_body(1, lambda: "unused") == "new body"  # cached under the new generation
