"""SeoSitemap pages: per-page filtering, keyset paging, batched resolution, exclusions, lastmod."""

import datetime
import logging
import types
import zoneinfo

import pytest
from django.apps import apps as django_apps
from django.core.paginator import EmptyPage
from django.db import connection
from django.template.loader import render_to_string
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from seo_suite.metadata import SeoMetadata
from seo_suite.providers import Context, Provider
from seo_suite.providers.registry import provider_registry
from seo_suite.resolver import Resolver
from seo_suite.sitemaps import AUTO, SeoSitemap
from seo_suite.sitemaps.lastmod import clean_lastmod
from tests.testapp.models import Article, Event, Page

pytestmark = pytest.mark.django_db

_SITE = types.SimpleNamespace(domain="example.com", name="example.com")
_HAS_SEOPATH = django_apps.is_installed("seo_suite.contrib.seopath")
_HAS_SEOOBJECT = django_apps.is_installed("seo_suite.contrib.seoobject")
_HAS_SITES = django_apps.is_installed("django.contrib.sites")
UTC = datetime.timezone.utc


def _articles(count, start=0, **fields):
    Article.objects.bulk_create(
        [Article(title=f"A{i}", slug=f"a{i}", **fields) for i in range(start, start + count)], batch_size=500
    )


def _sitemap(items_fn, **attrs):
    return type("_SM", (SeoSitemap,), {"items": lambda self: items_fn(), **attrs})()


def _locs(sitemap, page=1):
    return [url["location"] for url in sitemap.get_urls(page=page, site=_SITE, protocol="https")]


def _count_compute(monkeypatch):
    calls = []
    original = Resolver.compute

    def counting(self, context):
        calls.append(context)
        return original(self, context)

    monkeypatch.setattr(Resolver, "compute", counting)
    return calls


class TestPackage:
    def test_import_path_unchanged(self):
        from seo_suite.sitemaps import SeoSitemap as imported
        from seo_suite.sitemaps.base import SeoSitemap as base

        assert imported is base

    def test_page_size_is_djangos_by_default(self):
        # As in 0.4.0, so the page URLs of a section don't move on upgrade.
        assert SeoSitemap().limit == 50_000

    def test_page_size_setting(self, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAP_PAGE_SIZE": 10_000}
        assert SeoSitemap().limit == 10_000
        assert _sitemap(list, limit=7).limit == 7  # a subclass's own limit wins

    def test_page_size_set_on_the_instance(self):
        # 0.4.0 allowed self.limit = n (a plain class attribute then).
        sitemap = SeoSitemap()
        sitemap.limit = 25
        assert sitemap.limit == 25
        assert SeoSitemap().limit == 50_000

    @pytest.mark.parametrize("value", [0, -1, 50_001, "10000", True, 1.5])
    def test_bad_page_size_is_ignored_and_reported(self, settings, value):
        from seo_suite.sitemaps.checks import check_sitemap_settings

        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAP_PAGE_SIZE": value}
        assert SeoSitemap().limit == 50_000
        assert [message.id for message in check_sitemap_settings()] == ["seo_suite.E048"]

    def test_works_with_django_views(self, rf):
        from django.contrib.sitemaps import views

        _articles(3)
        sitemaps = {"articles": _sitemap(Article.objects.all)}
        request = rf.get("/sitemap.xml")
        response = views.sitemap(request, sitemaps=sitemaps, template_name="seo_suite/sitemap.xml")
        response.render()
        body = response.content.decode()
        assert body.count("<url>") == 3
        index = views.index(
            rf.get("/i.xml"),
            sitemaps=sitemaps,
            template_name="seo_suite/sitemap_index.xml",
            sitemap_url_name="seo_suite_sitemaps:section",
        )
        index.render()
        assert "/sitemap-articles.xml</loc>" in index.content.decode()


class TestPaging:
    def test_resolver_calls_for_a_page_equal_its_size(self, monkeypatch):
        _articles(25)
        calls = _count_compute(monkeypatch)
        sitemap = _sitemap(Article.objects.all, limit=10)
        assert len(_locs(sitemap, page=2)) == 10
        assert len(calls) == 10

    def test_pages_cut_by_primary_key(self):
        _articles(25)
        sitemap = _sitemap(Article.objects.all, limit=10)
        assert sitemap.paginator.num_pages == 3
        pages = [_locs(sitemap, page=n) for n in (1, 2, 3)]
        assert [len(page) for page in pages] == [10, 10, 5]
        expected = [f"https://example.com/articles/{a.slug}/" for a in Article.objects.order_by("pk")]
        assert sum(pages, []) == expected

    def test_meta_ordering_kept(self):
        # A model's Meta.ordering keeps the 0.4.0 order (Django's paginator); order_by("pk") opts in.
        from seo_suite.models import RobotsTxt
        from seo_suite.sitemaps.paging import keyset_source

        assert RobotsTxt._meta.ordering
        assert keyset_source(RobotsTxt.objects.all()) is None
        assert keyset_source(RobotsTxt.objects.order_by("pk")) is not None
        assert keyset_source(RobotsTxt.objects.order_by()) is not None

    def test_no_ordering_paged_by_key_explicit_ordering_kept(self):
        from seo_suite.sitemaps.paging import keyset_source

        assert keyset_source(Article.objects.all()) is not None
        assert keyset_source(Article.objects.order_by("pk")) is not None
        assert keyset_source(Article.objects.order_by("-title")) is None
        assert keyset_source(Article.objects.all()[:5]) is None
        assert keyset_source([1, 2]) is None

    def test_keyset_page_with_bounds_skips_count(self):
        _articles(25)
        sitemap = _sitemap(Article.objects.all, limit=10)
        pages = sitemap._seo_pages()
        assert pages.num_pages == 3 and len(pages.bounds) == 2
        with CaptureQueriesContext(connection) as ctx:
            urls = sitemap._seo_get_urls(3, _SITE, "https", bounds=pages.bounds)
        assert len(urls) == 5
        assert not [q for q in ctx.captured_queries if "COUNT(" in q["sql"].upper()]
        assert not [q for q in ctx.captured_queries if "OFFSET" in q["sql"].upper()]

    def test_page_without_bounds_needs_no_count(self):
        _articles(25)
        sitemap = _sitemap(Article.objects.all, limit=10)
        with CaptureQueriesContext(connection) as ctx:
            assert len(_locs(sitemap, page=3)) == 5
        assert not [q for q in ctx.captured_queries if "COUNT(" in q["sql"].upper()]
        with pytest.raises(EmptyPage):
            _locs(sitemap, page=4)

    def test_index_scan_one_query_per_page(self):
        _articles(30)
        sitemap = _sitemap(Article.objects.all, limit=10)
        with CaptureQueriesContext(connection) as ctx:
            pages = sitemap._seo_pages()
        # 3 full pages, then an empty probe: no COUNT, no separate MAX per page.
        assert pages.num_pages == 3 and len(pages.bounds) == 2
        assert len(ctx.captured_queries) == 4

    def test_last_page_capped_when_rows_were_added(self):
        _articles(25)
        sitemap = _sitemap(Article.objects.all, limit=10)
        bounds = sitemap._seo_pages().bounds
        _articles(30, start=100)
        urls = sitemap._seo_get_urls(3, _SITE, "https", bounds=bounds)
        assert len(urls) == 10

    def test_shared_instance_keeps_per_call_state(self):
        # Django's own views may share one instance between threads. A call that runs
        # inside another (as an interleaved thread would) must not clear the outer
        # call's domain: the state lives in a context variable, not on the instance.
        _articles(3)
        other = types.SimpleNamespace(domain="other.example", name="other")
        inner = []

        def include_item(self, item):
            if not inner:
                inner.append(None)
                inner[0] = [u["location"] for u in self.get_urls(site=other, protocol="https")]
            return True

        sitemap = _sitemap(Article.objects.all, include_item=include_item)
        outer = _locs(sitemap)
        assert all(loc.startswith("https://example.com/") for loc in outer) and len(outer) == 3
        assert all(loc.startswith("https://other.example/") for loc in inner[0])

    def test_exclusion_reasons_in_order(self, settings):
        settings.SEO_SUITE = {"SITEMAP_EXCLUDE": ["/articles/a2/"]}
        _articles(3)
        from seo_suite.sitemaps.base import Exclusion

        sitemap = _sitemap(Article.objects.all, include_item=lambda self, item: item.slug != "a1")
        entries = sitemap._seo_candidates(1, _SITE)
        assert [(e.item.slug, e.excluded) for e in entries] == [
            ("a0", None),
            ("a1", Exclusion.INCLUDE_ITEM),
            ("a2", Exclusion.SITEMAP_EXCLUDE),
        ]

    def test_queries_per_page_do_not_grow_with_the_section(self):
        def queries(total):
            Article.objects.all().delete()
            _articles(total)
            sitemap = _sitemap(Article.objects.all, limit=200)
            with CaptureQueriesContext(connection) as ctx:
                assert len(_locs(sitemap, page=2)) == 200
            return len(ctx.captured_queries)

        queries(1_000)  # warm-up: the current Site and ContentType caches
        assert queries(1_000) == queries(10_000)

    def test_filters_run_per_page(self):
        # Page boundaries come from the raw items; a left-out item makes its page shorter.
        _articles(20)
        sitemap = _sitemap(Article.objects.all, limit=10, include_item=lambda self, item: item.slug != "a3")
        assert len(_locs(sitemap, page=1)) == 9
        assert len(_locs(sitemap, page=2)) == 10

    def test_i18n_page_holds_limit_urls(self):
        _articles(7)
        sitemap = _sitemap(Article.objects.all, limit=6, i18n=True)
        # 3 languages: 2 items (6 URLs) per page.
        assert sitemap.paginator.num_pages == 4
        assert len(sitemap.get_urls(page=1, site=_SITE, protocol="https")) == 6
        # The same path in every language: with location_cleanup it is listed once.
        sitemap = _sitemap(Article.objects.all, limit=6, i18n=True, location_cleanup=True)
        assert len(sitemap.get_urls(page=1, site=_SITE, protocol="https")) == 2

    def test_section_of_exact_multiple(self):
        _articles(20)
        sitemap = _sitemap(Article.objects.all, limit=10)
        pages = sitemap._seo_pages()
        assert pages.num_pages == 2 and len(pages.bounds) == 1
        assert len(_locs(sitemap, page=2)) == 10
        with pytest.raises(EmptyPage):
            _locs(sitemap, page=3)

    def test_deleted_rows_between_index_and_page(self):
        _articles(25)
        sitemap = _sitemap(Article.objects.all, limit=10)
        bounds = sitemap._seo_pages().bounds
        Article.objects.filter(slug__in=["a10", "a11"]).delete()
        assert len(sitemap._seo_get_urls(2, _SITE, "https", bounds=bounds)) == 8

    def test_non_integer_keys_use_the_paginator(self):
        from seo_suite.sitemaps.paging import keyset_source
        from tests.testapp.models import ExternalCode, ExternalDocument

        assert keyset_source(ExternalDocument.objects.all()) is None
        assert keyset_source(ExternalCode.objects.all()) is None

    def test_page_number_overflow_is_an_empty_page(self):
        _articles(1)
        with pytest.raises(EmptyPage):
            _locs(_sitemap(Article.objects.all), page=10**20)

    def test_empty_section_has_one_empty_page(self):
        sitemap = _sitemap(Article.objects.all)
        assert sitemap._seo_pages().num_pages == 1
        assert _locs(sitemap) == []


class TestExclusion:
    def test_include_item_hook(self):
        _articles(3)
        sitemap = _sitemap(Article.objects.all, include_item=lambda self, item: item.slug != "a1")
        assert _locs(sitemap) == ["https://example.com/articles/a0/", "https://example.com/articles/a2/"]

    def test_prefix_and_glob_patterns(self):
        items = [
            types.SimpleNamespace(get_absolute_url=lambda u=u: u)
            for u in ("/search/q/", "/tag/x/page/2/", "/tag/x/", "/keep/")
        ]
        conf = {"SITEMAP_EXCLUDE": ["/search/", "/tag/*/page/*"]}
        with override_settings(SEO_SUITE=conf):
            assert _locs(_sitemap(lambda: items)) == ["https://example.com/tag/x/", "https://example.com/keep/"]

    def test_patterns_are_case_sensitive_and_not_regex(self):
        items = [types.SimpleNamespace(get_absolute_url=lambda u=u: u) for u in ("/Search/", "/a.b/", "/axb/")]
        with override_settings(SEO_SUITE={"SITEMAP_EXCLUDE": ["/search/", "/a.b/"]}):
            assert _locs(_sitemap(lambda: items)) == ["https://example.com/Search/", "https://example.com/axb/"]

    def test_include_item_runs_before_resolution(self, monkeypatch):
        _articles(4)
        calls = _count_compute(monkeypatch)
        sitemap = _sitemap(Article.objects.all, include_item=lambda self, item: item.slug == "a0")
        assert len(_locs(sitemap)) == 1
        assert len(calls) == 1

    def test_cross_host_canonical_left_out(self):
        class _Item:
            def __init__(self, url, canonical):
                self.url, self.canonical = url, canonical

            def get_absolute_url(self):
                return self.url

            def get_seo_metadata(self, context=None):
                return SeoMetadata.partial(canonical_url=self.canonical)

        items = [_Item("/a/", "https://other.example.org/a/"), _Item("/b/", "https://EXAMPLE.com/b/")]
        sitemap = _sitemap(lambda: items, exclude_cross_host_canonical=True)
        assert _locs(sitemap) == ["https://example.com/b/"]
        # Off by default (0.4.0): listed at its own location.
        assert _locs(_sitemap(lambda: items)) == ["https://example.com/a/", "https://example.com/b/"]

    def test_duplicate_loc_listed_once_with_location_cleanup(self):
        class _Item:
            def get_absolute_url(self):
                return "/same/"

        assert _locs(_sitemap(lambda: [_Item(), _Item()], location_cleanup=True)) == ["https://example.com/same/"]
        # Off by default: listed twice, as 0.4.0 did.
        assert _locs(_sitemap(lambda: [_Item(), _Item()])) == ["https://example.com/same/"] * 2

    def test_non_ascii_canonical_encoded_with_location_cleanup(self):
        item = types.SimpleNamespace(
            get_absolute_url=lambda: "/x/",
            get_seo_metadata=lambda context=None: SeoMetadata.partial(canonical_url="/café/"),
        )
        assert _locs(_sitemap(lambda: [item])) == ["https://example.com/café/"]
        assert _locs(_sitemap(lambda: [item], location_cleanup=True)) == ["https://example.com/caf%C3%A9/"]

    def test_i18n_alternates_omit_left_out_language(self):
        from django.utils import translation

        class _Item:
            def get_absolute_url(self):
                return f"/{translation.get_language()}/x/"

            def get_seo_metadata(self, context=None):
                robots = "noindex" if translation.get_language() == "ru" else "index"
                return SeoMetadata.partial(robots=robots)

        sitemap = _sitemap(lambda: [_Item()], i18n=True, alternates=True, x_default=True)
        urls = sitemap.get_urls(site=_SITE, protocol="https")
        assert [url["location"] for url in urls] == ["https://example.com/en/x/", "https://example.com/th/x/"]
        langs = [alt["lang_code"] for alt in urls[0]["alternates"]]
        assert langs == ["en", "th", "x-default"]


@pytest.mark.skipif(not _HAS_SEOPATH, reason="seopath contrib app not installed")
class TestPrefetchPaths:
    def _resolved(self, sitemap):
        sitemap.get_urls(site=types.SimpleNamespace(domain="example.com", name="x", id=2), protocol="https")

    def _compare(self, rows, items, site_id=2, language="en"):
        """Robots of each item: batched (prefetch) vs one lookup per item."""
        from seo_suite.contrib.seopath.models import SeoPath
        from seo_suite.contrib.seopath.provider import PathProvider
        from seo_suite.providers.prefetch import PrefetchBatch

        for row in rows:
            SeoPath.objects.create(**row)
        provider = PathProvider()
        single = [provider.provide(Context(path=path, site_id=site_id, language=language)) for path in items]
        batch = PrefetchBatch()
        contexts = [Context(path=path, site_id=site_id, language=language, batch=batch) for path in items]
        batch.set(provider, provider.prefetch(contexts))
        batched = [provider.provide(context) for context in contexts]

        def robots(md):
            return None if md is None else md.robots

        return [robots(md) for md in single], [robots(md) for md in batched]

    def test_site_language_and_all_sites_rows(self):
        rows = [
            {"path": "/a/", "robots": "noindex"},  # all sites, all languages
            {"path": "/a/", "site_id": 2, "robots": "nofollow"},  # this site wins
            {"path": "/b/", "site_id": 3, "robots": "noindex"},  # another site
            {"path": "/c/", "language": "en", "robots": "noarchive"},
            {"path": "/c/", "language": "ru", "robots": "noindex"},
        ]
        single, batched = self._compare(rows, ["/a/", "/b/", "/c/", "/d/"])
        assert single == batched == ["nofollow", None, "noarchive", None]

    def test_case_of_paths_matches_single_lookup(self):
        # MySQL and MariaDB compare paths case-insensitively; the batch must agree with
        # one lookup per path on every database.
        rows = [{"path": "/Mixed/", "robots": "noindex"}, {"path": "/lower/", "robots": "nofollow"}]
        single, batched = self._compare(rows, ["/mixed/", "/lower/", "/LOWER/"])
        assert single == batched
        if connection.vendor != "mysql":
            assert single == [None, "nofollow", None]

    def test_collation_twins_fall_back_to_single_lookups(self, monkeypatch):
        # A path that a case- or accent-insensitive collation equates with another
        # requested path (or a returned row) is looked up on its own.
        from seo_suite.contrib.seopath import provider as provider_module

        monkeypatch.setattr(provider_module, "_EXACT_VENDORS", frozenset())
        rows = [{"path": "/cafe/", "robots": "noindex"}, {"path": "/x/", "robots": "nofollow"}]
        single, batched = self._compare(rows, ["/Café/", "/cafe/", "/x/", "/y/"])
        assert single == batched

    def test_collation_key(self):
        from seo_suite.contrib.seopath.provider import _collation_key

        assert _collation_key("/Café/ ") == _collation_key("/cafe/")
        assert _collation_key("/a/") != _collation_key("/b/")

    def test_page_resolves_with_chunked_queries(self, monkeypatch):
        from seo_suite.contrib.seopath.models import SeoPath
        from seo_suite.providers import prefetch

        monkeypatch.setattr(prefetch, "MAX_CHUNK", 4)
        _articles(10)
        SeoPath.objects.create(path="/articles/a7/", robots="noindex")
        sitemap = _sitemap(Article.objects.all)
        with CaptureQueriesContext(connection) as ctx:
            locs = _locs(sitemap)
        assert "https://example.com/articles/a7/" not in locs and len(locs) == 9
        seopath_queries = [q for q in ctx.captured_queries if SeoPath._meta.db_table in q["sql"]]
        assert len(seopath_queries) == 3  # ceil(10 / 4)


@pytest.mark.skipif(not _HAS_SEOOBJECT, reason="seoobject contrib app not installed")
class TestPrefetchObjects:
    def test_batched_equals_single(self):
        from django.contrib.contenttypes.models import ContentType

        from seo_suite.contrib.seoobject.models import SeoObject

        _articles(4)
        a0, a1, a2, _a3 = Article.objects.order_by("pk")
        ct = ContentType.objects.get_for_model(Article)
        SeoObject.objects.create(content_type=ct, object_id=a0.pk, robots="noindex")
        SeoObject.objects.create(content_type=ct, object_id=a1.pk, site_id=9, robots="noindex")
        SeoObject.objects.create(content_type=ct, object_id=a2.pk, canonical="/moved/")
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.article"]}):
            sitemap = _sitemap(Article.objects.all)
            batched = _locs(sitemap)
            single = [SeoSitemap()._seo_resolve(a) for a in Article.objects.order_by("pk")]
        assert batched == [
            "https://example.com/articles/a1/",
            "https://example.com/moved/",
            "https://example.com/articles/a3/",
        ]
        assert [md.robots for md in single][0] == "noindex"
        assert single[2].canonical_url.endswith("/moved/")


class TestPrefetchHook:
    def test_default_is_a_no_op(self):
        class _P(Provider):
            def provide(self, context):
                return None

        assert _P().prefetch([Context()]) is None
        assert Context().prefetched(_P(), "default") == "default"

    def test_failing_prefetch_is_logged_and_page_renders(self, caplog):
        class _Bad(Provider):
            priority = 35

            def provide(self, context):
                return None

            def prefetch(self, contexts):
                raise RuntimeError("boom")

        _articles(2)
        provider_registry.register(_Bad(), name="tests.bad_prefetch")
        try:
            with caplog.at_level(logging.ERROR, logger="seo_suite"):
                assert len(_locs(_sitemap(Article.objects.all))) == 2
        finally:
            provider_registry.unregister("tests.bad_prefetch")
        assert "failed to prefetch" in caplog.text

    def test_extension_provider_receives_page_contexts(self):
        seen = []

        class _Batch(Provider):
            priority = 35

            def provide(self, context):
                if context.path in context.prefetched(self, set()):
                    return SeoMetadata.partial(robots="noindex")
                return None

            def prefetch(self, contexts):
                seen.append(len(contexts))
                assert all(context.batch is contexts[0].batch for context in contexts)
                return {"/articles/a1/"}

        _articles(3)
        provider_registry.register(_Batch(), name="tests.batch")
        try:
            locs = _locs(_sitemap(Article.objects.all))
        finally:
            provider_registry.unregister("tests.batch")
        assert seen == [3]
        assert "https://example.com/articles/a1/" not in locs


class TestLastmod:
    def test_auto_field_from_model(self):
        sitemap = _sitemap(Article.objects.all)
        assert sitemap.lastmod_field is AUTO
        assert sitemap._seo_lastmod_field() == "updated_at"
        assert _sitemap(Page.objects.all)._seo_lastmod_field() is None

    def test_get_latest_lastmod_is_one_query(self, django_assert_num_queries):
        when = datetime.datetime(2026, 3, 1, 12, 30, 15, 999, tzinfo=UTC)
        _articles(3, updated_at=when)
        for cleanup, expected in ((True, when.replace(microsecond=0)), (False, when)):
            sitemap = _sitemap(Article.objects.all, lastmod_cleanup=cleanup)
            sitemap._seo_lastmod_field()
            with django_assert_num_queries(1):
                assert sitemap.get_latest_lastmod() == expected

    def test_latest_ignores_future_rows_with_cleanup(self):
        past = datetime.datetime(2026, 1, 1, tzinfo=UTC)
        future = timezone.now() + datetime.timedelta(days=3)
        _articles(1, updated_at=past)
        _articles(1, start=1, updated_at=future)
        assert _sitemap(Article.objects.all, lastmod_cleanup=True).get_latest_lastmod() == past
        assert _sitemap(Article.objects.all).get_latest_lastmod() == future  # 0.4.0: as stored

    def test_latest_needs_every_row_without_cleanup(self):
        # Django's rule (and 0.4.0's): no section lastmod when an item has none.
        _articles(1, updated_at=datetime.datetime(2026, 1, 1, tzinfo=UTC))
        _articles(1, start=1, updated_at=None)
        assert _sitemap(Article.objects.all).get_latest_lastmod() is None

    def test_overridden_lastmod_gives_the_section_lastmod(self):
        # 0.4.0 (Django): the maximum of lastmod(item), whatever the override reads.
        early, late = datetime.datetime(2026, 1, 1, tzinfo=UTC), datetime.datetime(2026, 2, 1, tzinfo=UTC)
        _articles(1, updated_at=late)
        Page.objects.create(slug="p1", title="P1")
        Page.objects.create(slug="p2", title="P2")
        pages = _sitemap(Page.objects.all, lastmod=lambda self, item: early)
        assert pages.get_latest_lastmod() == early
        assert pages._seo_pages().lastmods == [early]
        articles = _sitemap(Article.objects.all, lastmod=lambda self, item: early)
        assert articles.get_latest_lastmod() == early  # not MAX(updated_at)

    def test_lastmod_falls_back_through_the_names(self):
        # 0.4.0 read the first set attribute among updated_at, modified, ...
        value = datetime.datetime(2026, 1, 1, tzinfo=UTC)
        item = types.SimpleNamespace(updated_at=None, modified=value)
        assert SeoSitemap().lastmod(item) == value

    @override_settings(USE_TZ=False)
    def test_latest_of_raw_dates_and_naive_datetimes(self):
        from seo_suite.sitemaps.lastmod import latest

        late = datetime.datetime(2026, 1, 2, 3, 4)
        assert latest([datetime.date(2026, 1, 1), late]) == late
        assert latest([datetime.date(2026, 1, 1), datetime.datetime(2026, 1, 2, tzinfo=UTC)]) is not None
        assert latest([datetime.date(2026, 1, 1), "2026-01-02"]) is None

    def test_no_field_means_no_lastmod(self, django_assert_num_queries):
        sitemap = _sitemap(Page.objects.all)
        sitemap._seo_lastmod_field()
        with django_assert_num_queries(0):
            assert sitemap.get_latest_lastmod() is None
        assert _sitemap(Article.objects.all, lastmod_field=None).get_latest_lastmod() is None

    def test_index_lastmod_per_page_at_boundaries(self):
        base = datetime.datetime(2026, 1, 1, tzinfo=UTC)
        Article.objects.bulk_create(
            [Article(title="x", slug=f"a{i}", updated_at=base + datetime.timedelta(days=i)) for i in range(25)]
        )
        pages = _sitemap(Article.objects.all, limit=10)._seo_pages()
        assert pages.lastmods == [base + datetime.timedelta(days=d) for d in (9, 19, 24)]

    def test_custom_ordering_falls_back_to_section_lastmod(self):
        Event.objects.create(slug="b", modified=datetime.date(2026, 2, 1))
        Event.objects.create(slug="a", modified=datetime.date(2026, 1, 1))
        sitemap = _sitemap(lambda: Event.objects.order_by("slug"), limit=1)
        pages = sitemap._seo_pages()
        assert pages.bounds is None
        assert pages.lastmods == [datetime.date(2026, 2, 1)] * 2
        assert _locs(sitemap, page=1) == ["https://example.com/events/a/"]

    def test_date_field_without_time_zones(self, settings):
        settings.USE_TZ = False
        Event.objects.create(slug="a", modified=datetime.date(2026, 2, 1))
        sitemap = _sitemap(lambda: Event.objects.all(), lastmod_field="modified")
        assert sitemap._seo_pages().lastmods == [datetime.date(2026, 2, 1)]
        assert sitemap.get_urls(site=_SITE, protocol="https")[0]["lastmod"] == datetime.date(2026, 2, 1)

    def test_future_value_dropped_naive_made_aware(self):
        now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        assert clean_lastmod(now + datetime.timedelta(seconds=1), now) is None
        assert clean_lastmod(datetime.date(2026, 6, 2), now) is None
        assert clean_lastmod(datetime.date(2026, 6, 1), now) == datetime.date(2026, 6, 1)
        naive = datetime.datetime(2026, 5, 1, 8, 0, 0, 123456)
        with override_settings(TIME_ZONE="Asia/Bangkok"):
            cleaned = clean_lastmod(naive, now)
        assert cleaned.tzinfo is not None and cleaned.microsecond == 0
        assert cleaned.utcoffset() == datetime.timedelta(hours=7)
        assert clean_lastmod("2026-01-01", now) is None

    def test_written_with_time_and_offset(self):
        when = datetime.datetime(2026, 3, 1, 12, 30, 15, tzinfo=zoneinfo.ZoneInfo("UTC"))
        context = {"urlset": [{"location": "https://e.x/", "lastmod": when, "alternates": []}], "namespaces": []}
        with override_settings(TIME_ZONE="Asia/Bangkok"):
            body = render_to_string("seo_suite/sitemap.xml", context)
        # Written in the current time zone, always with its offset.
        assert "<lastmod>2026-03-01T19:30:15+07:00</lastmod>" in body
        assert "xmlns:xhtml" not in body

    def test_future_item_lastmod_left_out_of_url_with_cleanup(self):
        future = timezone.now() + datetime.timedelta(days=1)
        _articles(1, updated_at=future)
        urls = _sitemap(Article.objects.all, lastmod_cleanup=True).get_urls(site=_SITE, protocol="https")
        assert len(urls) == 1 and urls[0]["lastmod"] is None
        urls = _sitemap(Article.objects.all).get_urls(site=_SITE, protocol="https")
        assert urls[0]["lastmod"] == future  # off by default, as in 0.4.0

    def test_list_items_keep_attribute_lookup(self):
        when = datetime.datetime(2026, 1, 1, tzinfo=UTC)
        item = types.SimpleNamespace(get_absolute_url=lambda: "/x/", modified=when)
        sitemap = _sitemap(lambda: [item])
        assert sitemap.lastmod(item) == when
        assert sitemap.get_latest_lastmod() == when


class TestGuard:
    def test_guard_lists_nothing_and_reads_nothing(self, django_assert_num_queries):
        _articles(2)
        with override_settings(SEO_SUITE={"INDEXING_GUARD": True}):
            sitemap = _sitemap(Article.objects.all)
            with django_assert_num_queries(0):
                assert _locs(sitemap) == []
                assert sitemap.paginator.count == 0
