"""Sitemap index and section views, section discovery, page cache and its invalidation, checks."""

import datetime
import logging
import xml.etree.ElementTree as ET

import pytest
from django.apps import apps as django_apps
from django.db.models.signals import post_save

from seo_suite.checks import check_cache_backend, check_sitemap_settings, check_sitemaps
from seo_suite.sitemaps import cache as sitemap_cache
from seo_suite.sitemaps import get_sitemap_classes, get_sitemaps
from tests.testapp.models import Article, Event, Page
from tests.testapp.sitemaps import ArticleSitemap, EventSitemap

pytestmark = pytest.mark.django_db

_HAS_SEOPATH = django_apps.is_installed("seo_suite.contrib.seopath")
_HAS_SEOOBJECT = django_apps.is_installed("seo_suite.contrib.seoobject")
# The domain of the URLs: the current Site's with django.contrib.sites, else the request's host.
HOST = "example.com" if django_apps.is_installed("django.contrib.sites") else "testserver"
NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
UTC = datetime.timezone.utc
SECTIONS = {"articles": "tests.testapp.sitemaps.ArticleSitemap", "events": "tests.testapp.sitemaps.EventSitemap"}


def _articles(count, **fields):
    Article.objects.bulk_create([Article(title=f"A{i}", slug=f"a{i}", **fields) for i in range(count)])


def _xml(response):
    assert response.status_code == 200, response.content
    assert response["Content-Type"].startswith("application/xml")
    return ET.fromstring(response.content)


def _locs(root):
    return [loc.text for loc in root.iterfind(".//sm:loc", NS)]


@pytest.fixture
def sections(settings):
    settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": SECTIONS}


@pytest.fixture
def cached(settings):
    settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": SECTIONS, "SITEMAP_CACHE_TTL": 300}
    yield
    from django.core.cache import cache

    cache.clear()


class TestDiscovery:
    def test_sections_in_setting_order(self, sections):
        assert list(get_sitemap_classes()) == ["articles", "events"]
        assert get_sitemap_classes()["events"] is EventSitemap
        first, second = get_sitemaps()["articles"], get_sitemaps()["articles"]
        assert isinstance(first, ArticleSitemap) and first is not second

    def test_bad_entries_skipped_and_logged(self, settings, caplog):
        settings.SEO_SUITE = {
            "SITEMAPS": {"ok": ArticleSitemap, "Bad Name": ArticleSitemap, "missing": "no.such.Class", "n": "os.path"}
        }
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            assert list(get_sitemaps()) == ["ok"]
        assert caplog.text.count("not usable") == 3

    def test_not_a_dict_is_empty(self, settings):
        settings.SEO_SUITE = {"SITEMAPS": ["tests.testapp.sitemaps.ArticleSitemap"]}
        assert get_sitemaps() == {}

    def test_exported_from_extension(self):
        from seo_suite import extension

        assert extension.get_sitemaps is get_sitemaps


class TestIndexView:
    def test_lists_every_page_with_its_lastmod(self, client, sections, settings):
        base = datetime.datetime(2026, 1, 1, tzinfo=UTC)
        Article.objects.bulk_create(
            [Article(title="x", slug=f"a{i}", updated_at=base + datetime.timedelta(days=i)) for i in range(5)]
        )
        Event.objects.create(slug="e", modified=datetime.date(2026, 2, 1))
        settings.TIME_ZONE = "UTC"
        ArticleSitemap.limit = 2
        try:
            root = _xml(client.get("/sitemap.xml"))
        finally:
            del ArticleSitemap.limit
        assert _locs(root) == [
            f"http://{HOST}/sitemap-articles.xml",
            f"http://{HOST}/sitemap-articles.xml?p=2",
            f"http://{HOST}/sitemap-articles.xml?p=3",
            f"http://{HOST}/sitemap-events.xml",
        ]
        lastmods = [node.text for node in root.iterfind(".//sm:lastmod", NS)]
        assert lastmods == [
            "2026-01-02T00:00:00+00:00",
            "2026-01-04T00:00:00+00:00",
            "2026-01-05T00:00:00+00:00",
            "2026-02-01",
        ]

    def test_without_sitemaps_and_sites_apps(self, client, sections):
        # The test settings install neither django.contrib.sitemaps nor (by default) sites.
        assert not django_apps.is_installed("django.contrib.sitemaps")
        _articles(1)
        response = client.get("/sitemap.xml")
        assert _locs(_xml(response))[0].endswith("/sitemap-articles.xml")
        assert response["X-Robots-Tag"] == "noindex"

    def test_broken_section_left_out(self, client, settings, caplog):
        settings.SEO_SUITE = {
            "SITEMAPS": {"broken": "tests.testapp.sitemaps.BrokenSitemap", "articles": SECTIONS["articles"]}
        }
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            root = _xml(client.get("/sitemap.xml"))
        assert _locs(root) == [f"http://{HOST}/sitemap-articles.xml"]
        assert "'broken' failed" in caplog.text

    def test_guard_lists_nothing(self, client, settings):
        settings.SEO_SUITE = {"SITEMAPS": SECTIONS, "INDEXING_GUARD": True}
        assert _locs(_xml(client.get("/sitemap.xml"))) == []
        assert _locs(_xml(client.get("/sitemap-articles.xml"))) == []


class TestPrefixedInclude:
    def test_index_links_to_pages_under_its_own_prefix(self, client, sections):
        _articles(1)
        locs = _locs(_xml(client.get("/h1dd3n/sitemap.xml")))
        assert locs[0] == f"http://{HOST}/h1dd3n/sitemap-articles.xml"
        assert all(loc.startswith(f"http://{HOST}/h1dd3n/") for loc in locs)
        assert _locs(_xml(client.get("/h1dd3n/sitemap-articles.xml"))) == [f"http://{HOST}/articles/a0/"]

    def test_cached_indexes_stay_apart(self, client, cached):
        # Regression: the index cache key must hold the index's own path, or the
        # first cached index (and its prefix) would be served at the other URL.
        _articles(1)
        for _round in range(2):
            plain = _locs(_xml(client.get("/sitemap.xml")))
            prefixed = _locs(_xml(client.get("/h1dd3n/sitemap.xml")))
            assert plain and not any("/h1dd3n/" in loc for loc in plain)
            assert prefixed and all(loc.startswith(f"http://{HOST}/h1dd3n/") for loc in prefixed)

    def test_default_include_keeps_its_links(self, client, sections):
        _articles(1)
        assert _locs(_xml(client.get("/sitemap.xml")))[0] == f"http://{HOST}/sitemap-articles.xml"

    def test_discovery_record_has_hidden_flag(self, settings):
        from seo_suite.sitemaps import sitemap_sections

        settings.SEO_SUITE = {"SITEMAPS": {"articles": ArticleSitemap}}
        assert [(s.name, s.hidden) for s in sitemap_sections()] == [("articles", False)]


class TestSectionView:
    def test_page_and_last_modified(self, client, sections):
        _articles(3, updated_at=datetime.datetime(2026, 1, 1, tzinfo=UTC))
        response = client.get("/sitemap-articles.xml")
        assert _locs(_xml(response)) == [f"http://{HOST}/articles/a{i}/" for i in range(3)]
        assert response["Last-Modified"] == "Thu, 01 Jan 2026 00:00:00 GMT"

    @pytest.mark.parametrize(
        "query", ["?p=2", "?p=0", "?p=x", "?p=%C2%B2", "?p=-1", "?p=99999999999999999999", "?p=1000001"]
    )
    def test_bad_page_is_404(self, client, sections, query):
        _articles(1)
        assert client.get(f"/sitemap-articles.xml{query}").status_code == 404

    def test_no_last_modified_when_an_entry_has_no_lastmod(self, client, sections):
        Article.objects.create(title="a", slug="dated", updated_at=datetime.datetime(2026, 1, 1, tzinfo=UTC))
        Article.objects.create(title="b", slug="undated")
        response = client.get("/sitemap-articles.xml")
        assert len(_locs(_xml(response))) == 2
        assert "Last-Modified" not in response

    def test_unknown_section_is_404(self, client, sections):
        assert client.get("/sitemap-nope.xml").status_code == 404

    def test_alternates_declare_their_namespace(self, client, settings):
        class _I18n(ArticleSitemap):
            i18n = True
            alternates = True

        settings.SEO_SUITE = {"SITEMAPS": {"articles": _I18n}}
        _articles(1)
        body = client.get("/sitemap-articles.xml").content.decode()
        assert 'xmlns:xhtml="http://www.w3.org/1999/xhtml"' in body
        ET.fromstring(body)


class TestRequestCost:
    @pytest.mark.parametrize("url", ["/en/about/", "/missing/"])
    def test_no_queries_added_to_pages(self, client, settings, url):
        # Other apps may query on a 404 (the redirects middleware does); sitemaps add none.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def count(conf):
            settings.SEO_SUITE = conf
            client.get(url)  # warm-up
            with CaptureQueriesContext(connection) as ctx:
                client.get(url)
            return len(ctx.captured_queries)

        assert count({}) == count({"SITEMAPS": SECTIONS, "SITEMAP_CACHE_TTL": 300})


class TestPageCache:
    def test_hit_serves_without_queries(self, client, cached, django_assert_num_queries):
        _articles(2)
        first = client.get("/sitemap-articles.xml")
        with django_assert_num_queries(0):
            second = client.get("/sitemap-articles.xml")
        assert first.content == second.content

    def test_index_caches_bounds_for_pages(self, client, cached, django_assert_max_num_queries):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        _articles(5)
        ArticleSitemap.limit = 2
        try:
            client.get("/sitemap.xml")
            with CaptureQueriesContext(connection) as ctx:
                root = _xml(client.get("/sitemap-articles.xml?p=3"))
        finally:
            del ArticleSitemap.limit
        assert _locs(root) == [f"http://{HOST}/articles/a4/"]
        assert not [q for q in ctx.captured_queries if "COUNT(" in q["sql"].upper()]

    def test_item_change_expires_page(self, client, cached, django_capture_on_commit_callbacks):
        _articles(1)
        client.get("/sitemap-articles.xml")
        with django_capture_on_commit_callbacks(execute=True):
            Article.objects.create(title="new", slug="new")
        assert "/articles/new/" in client.get("/sitemap-articles.xml").content.decode()

    @pytest.mark.skipif(not _HAS_SEOPATH, reason="seopath contrib app not installed")
    def test_seopath_change_expires_page(self, client, cached, django_capture_on_commit_callbacks):
        from seo_suite.contrib.seopath.models import SeoPath

        _articles(1)
        assert "/articles/a0/" in client.get("/sitemap-articles.xml").content.decode()
        with django_capture_on_commit_callbacks(execute=True):
            SeoPath.objects.create(path="/articles/a0/", robots="noindex")
        assert "/articles/a0/" not in client.get("/sitemap-articles.xml").content.decode()

    @pytest.mark.skipif(not _HAS_SEOOBJECT, reason="seoobject contrib app not installed")
    def test_seoobject_change_expires_page(self, client, settings, django_capture_on_commit_callbacks):
        from django.contrib.contenttypes.models import ContentType
        from django.core.cache import cache

        from seo_suite.contrib.seoobject.models import SeoObject

        settings.SEO_SUITE = {"SITEMAPS": SECTIONS, "SITEMAP_CACHE_TTL": 300, "OBJECT_MODELS": ["testapp.article"]}
        try:
            _articles(1)
            article = Article.objects.get()
            assert "/articles/a0/" in client.get("/sitemap-articles.xml").content.decode()
            with django_capture_on_commit_callbacks(execute=True):
                SeoObject.objects.create(
                    content_type=ContentType.objects.get_for_model(Article), object_id=article.pk, robots="noindex"
                )
            assert "/articles/a0/" not in client.get("/sitemap-articles.xml").content.decode()
        finally:
            cache.clear()

    def test_receivers_only_for_registered_models(self, cached):
        connected = sitemap_cache.connected_models()
        assert Article in connected and Event in connected
        assert Page not in connected
        uid = "seo_suite_sitemap_invalidate_save"
        senders = {key[1] for key, *_ in post_save.receivers if key[0] == uid}
        assert senders == {id(model) for model in connected}

    def test_no_receivers_without_ttl(self, sections):
        assert sitemap_cache.connected_models() == frozenset()

    def test_cache_error_serves_uncached(self, client, cached, monkeypatch):
        def broken(*args, **kwargs):
            raise ConnectionError("cache down")

        monkeypatch.setattr(sitemap_cache, "_read_counter", broken)
        _articles(1)
        assert _locs(_xml(client.get("/sitemap-articles.xml"))) == [f"http://{HOST}/articles/a0/"]


class TestChecks:
    def test_valid_configuration_is_silent(self, sections):
        assert check_sitemaps() == [] and check_sitemap_settings() == []

    def test_e040_bad_entries(self, settings):
        settings.SEO_SUITE = {"SITEMAPS": {"Bad": SECTIONS["articles"], "x": "no.such.Path", "y": "os.path"}}
        assert [m.id for m in check_sitemaps()] == ["seo_suite.E040"] * 3
        settings.SEO_SUITE = {"SITEMAPS": ["x"]}
        assert [m.id for m in check_sitemaps()] == ["seo_suite.E040"]

    @pytest.mark.parametrize(
        ("conf", "check_id"),
        [
            ({"SITEMAP_EXCLUDE": "/search/"}, "seo_suite.E041"),
            ({"SITEMAP_EXCLUDE": [1]}, "seo_suite.E041"),
            ({"SITEMAP_CACHE_TTL": -1}, "seo_suite.E042"),
            ({"SITEMAP_CACHE_TTL": "60"}, "seo_suite.E042"),
        ],
    )
    def test_e041_e042_types(self, settings, conf, check_id):
        settings.SEO_SUITE = conf
        assert [m.id for m in check_sitemap_settings()] == [check_id]

    def test_w040_entry_without_slash(self, settings):
        settings.SEO_SUITE = {"SITEMAP_EXCLUDE": ["search/", "/ok/"]}
        assert [m.id for m in check_sitemap_settings()] == ["seo_suite.W040"]

    def test_w006_covers_sitemap_cache(self, settings):
        settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}
        settings.SEO_SUITE = {"SITEMAP_CACHE_TTL": 60}
        assert [m.id for m in check_cache_backend()] == ["seo_suite.W006"]

    def test_bad_values_ignored_at_runtime(self, settings):
        settings.SEO_SUITE = {"SITEMAP_EXCLUDE": "/search/", "SITEMAP_CACHE_TTL": "60"}
        from seo_suite.sitemaps.exclude import exclude_patterns

        assert exclude_patterns() == ()
        assert sitemap_cache.cache_ttl() == 0
