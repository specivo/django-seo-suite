"""SeoSitemap location/lastmod/noindex + Django i18n alternates."""

import datetime
import types

import pytest
from django.apps import apps as _apps
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from seo_suite.sitemaps import SeoSitemap

# The sitemap resolves items through the resolver, whose providers query the DB.
pytestmark = pytest.mark.django_db


class _Item:
    def __init__(self, url, canonical=None, updated_at=None):
        self._url = url
        self._canonical = canonical
        self.updated_at = updated_at

    def get_absolute_url(self):
        return self._url

    def get_seo_metadata(self, context=None):
        from seo_suite.metadata import SeoMetadata

        if self._canonical is None:
            return SeoMetadata.partial()
        return SeoMetadata.partial(canonical_url=self._canonical)


class TestLocation:
    def test_location_uses_seo_canonical(self):
        sm = SeoSitemap()
        item = _Item("/fallback/", canonical="/canonical/path/")
        assert sm.location(item) == "/canonical/path/"

    def test_absolute_canonical_reduced_to_path(self):
        sm = SeoSitemap()
        item = _Item("/fallback/", canonical="https://example.com/abs/?x=1")
        assert sm.location(item) == "/abs/?x=1"

    def test_falls_back_to_get_absolute_url(self):
        sm = SeoSitemap()
        item = _Item("/fallback/")
        assert sm.location(item) == "/fallback/"


class TestLastmod:
    def test_lastmod_from_updated_at(self):
        sm = SeoSitemap()
        when = datetime.datetime(2026, 1, 1, 0, 0, 0)
        assert sm.lastmod(_Item("/x/", updated_at=when)) == when

    def test_lastmod_none_when_absent(self):
        sm = SeoSitemap()
        item = _Item("/x/")
        item.updated_at = None
        assert sm.lastmod(item) is None


class _LangItem(_Item):
    """An item whose URL carries the active language, like an ``i18n_patterns`` URL."""

    def get_absolute_url(self):
        from django.utils import translation

        return f"/{translation.get_language()}{self._url}"


class TestI18nSitemapAlternates:
    def test_get_urls_emits_alternates_and_x_default(self):
        class _SM(SeoSitemap):
            i18n = True
            alternates = True
            x_default = True

            def items(self):
                return [_LangItem("/about/")]

        site = types.SimpleNamespace(domain="example.com", name="example.com")
        urls = _SM().get_urls(site=site, protocol="https")
        # i18n -> one entry per language
        assert len(urls) == 3
        entry = urls[0]
        assert "alternates" in entry
        hreflangs = {alt["lang_code"] for alt in entry["alternates"]}
        assert "x-default" in hreflangs


# --------------------------------------------------------------------------
# <loc> comes from the resolver; noindex items are skipped.
# --------------------------------------------------------------------------
_SITE = types.SimpleNamespace(domain="example.com", name="example.com")
_HAS_SEOPATH = _apps.is_installed("seo_suite.contrib.seopath")
_HAS_SEOOBJECT = _apps.is_installed("seo_suite.contrib.seoobject")


class _RobotsItem(_Item):
    def __init__(self, url, robots):
        super().__init__(url)
        self._robots = robots

    def get_seo_metadata(self, context=None):
        from seo_suite.metadata import SeoMetadata

        return SeoMetadata.partial(robots=self._robots)


def _locations(sitemap):
    return [entry["location"] for entry in sitemap.get_urls(site=_SITE, protocol="https")]


def _sitemap(items, **attrs):
    return type("_SM", (SeoSitemap,), {"items": lambda self: list(items), **attrs})()


class TestResolvedLocation:
    @pytest.mark.skipif(not _HAS_SEOOBJECT, reason="seoobject contrib app not installed")
    def test_seoobject_canonical_used(self):
        from django.contrib.contenttypes.models import ContentType

        from seo_suite.contrib.seoobject.models import SeoObject
        from tests.testapp.models import Listing

        listing = Listing.objects.create(name="L", slug="l")
        SeoObject.objects.create(
            content_type=ContentType.objects.get_for_model(listing), object_id=listing.pk, canonical="/canon/"
        )
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.listing"]}):
            assert _locations(_sitemap(Listing.objects.all())) == ["https://example.com/canon/"]

    @pytest.mark.skipif(not _HAS_SEOPATH, reason="seopath contrib app not installed")
    def test_seopath_canonical_used(self):
        from seo_suite.contrib.seopath.models import SeoPath
        from tests.testapp.models import Listing

        Listing.objects.create(name="L", slug="l")
        SeoPath.objects.create(path="/listings/l/", canonical="/canon-path/")
        assert _locations(_sitemap(Listing.objects.all())) == ["https://example.com/canon-path/"]

    def test_cross_domain_canonical_left_out(self):
        item = _Item("/fallback/", canonical="https://other.example.org/x/")
        assert _locations(_sitemap([item])) == []

    def test_cross_domain_canonical_kept_on_own_url_when_disabled(self):
        # The 0.4.0 behaviour: the item's own URL, not the other host's.
        item = _Item("/fallback/", canonical="https://other.example.org/x/")
        sitemap = _sitemap([item], exclude_cross_host_canonical=False)
        assert _locations(sitemap) == ["https://example.com/fallback/"]

    def test_same_domain_absolute_canonical_reduced_to_path(self):
        item = _Item("/fallback/", canonical="https://example.com/abs/?x=1")
        assert _locations(_sitemap([item])) == ["https://example.com/abs/?x=1"]

    def test_no_per_item_jsonld_queries(self, django_assert_max_num_queries):
        from tests.testapp.models import Author, Post

        n = 5
        for i in range(n):
            Post.objects.create(title=f"P{i}", slug=f"p{i}", author=Author.objects.create(name=f"A{i}"))
        sitemap = _sitemap(Post.objects.all())
        # 1 query for the items, the SeoPath lookup per item when that app is
        # installed, 1 for the current Site when the sites framework is on.
        per_item = 1 if _HAS_SEOPATH else 0
        with django_assert_max_num_queries(1 + n * per_item + 1):
            with CaptureQueriesContext(connection) as ctx:
                locations = _locations(sitemap)
        assert locations == [f"https://example.com/posts/p{i}/" for i in range(n)]
        author_table = Author._meta.db_table
        assert not [q["sql"] for q in ctx.captured_queries if author_table in q["sql"]]


class TestExcludeNoindex:
    def test_noindex_item_left_out(self):
        items = [_RobotsItem("/a/", "noindex,follow"), _RobotsItem("/b/", "index,follow")]
        assert _locations(_sitemap(items)) == ["https://example.com/b/"]

    def test_noindex_item_kept_when_disabled(self):
        items = [_RobotsItem("/a/", "noindex,follow"), _RobotsItem("/b/", "index,follow")]
        sitemap = _sitemap(items, exclude_noindex=False)
        assert _locations(sitemap) == ["https://example.com/a/", "https://example.com/b/"]

    def test_robots_none_left_out(self):
        assert _locations(_sitemap([_RobotsItem("/a/", "NONE")])) == []

    def test_each_item_resolved_once(self, monkeypatch):
        from seo_suite.resolver import Resolver

        calls = []
        original = Resolver.compute

        def counting(self, context):
            calls.append(context.object)
            return original(self, context)

        monkeypatch.setattr(Resolver, "compute", counting)
        items = [_RobotsItem("/a/", "index"), _RobotsItem("/b/", "index")]
        _locations(_sitemap(items))
        assert len(calls) == 2

    def test_i18n_noindex_excluded_per_language(self):
        items = [_RobotsItem("/about/", "noindex")]
        assert _locations(_sitemap(items, i18n=True)) == []


@pytest.mark.skipif(not _HAS_SEOPATH, reason="seopath contrib app not installed")
class TestSiteScope:
    """Items are resolved for the site Django passes to ``get_urls``, not the default site."""

    def _site(self, site_id):
        return types.SimpleNamespace(domain="example.com", name="example.com", id=site_id)

    def _urls(self, sitemap, site):
        return [entry["location"] for entry in sitemap.get_urls(site=site, protocol="https")]

    def test_site_specific_rule_follows_sitemap_site(self):
        from seo_suite.contrib.seopath.models import SeoPath
        from tests.testapp.models import Listing

        Listing.objects.create(name="L", slug="l")
        SeoPath.objects.create(path="/listings/l/", site_id=2, canonical="/site-two/")
        sitemap = _sitemap(Listing.objects.all())
        assert self._urls(sitemap, self._site(2)) == ["https://example.com/site-two/"]
        assert self._urls(sitemap, self._site(1)) == ["https://example.com/listings/l/"]

    def test_noindex_of_another_site_does_not_hide_item(self):
        from seo_suite.contrib.seopath.models import SeoPath
        from tests.testapp.models import Listing

        Listing.objects.create(name="L", slug="l")
        SeoPath.objects.create(path="/listings/l/", site_id=2, robots="noindex")
        sitemap = _sitemap(Listing.objects.all())
        assert self._urls(sitemap, self._site(2)) == []
        assert self._urls(sitemap, self._site(1)) == ["https://example.com/listings/l/"]

    def test_site_without_id_falls_back_to_current_site(self, monkeypatch):
        import seo_suite.sites

        monkeypatch.setattr(seo_suite.sites, "get_current_site_id", lambda request=None: 7)
        assert SeoSitemap().get_seo_site_id(_SITE) == 7
        assert SeoSitemap().get_seo_site_id(self._site(3)) == 3

    def test_hook_can_be_overridden(self):
        from seo_suite.contrib.seopath.models import SeoPath
        from tests.testapp.models import Listing

        Listing.objects.create(name="L", slug="l")
        SeoPath.objects.create(path="/listings/l/", site_id=5, canonical="/site-five/")
        sitemap = _sitemap(Listing.objects.all(), get_seo_site_id=lambda self, site: 5)
        assert self._urls(sitemap, _SITE) == ["https://example.com/site-five/"]
