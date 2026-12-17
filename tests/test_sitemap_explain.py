"""``seo_sitemap explain`` / ``coverage`` and the admin page: why a URL is in or out of the sitemap."""

from __future__ import annotations

import datetime
import json
from io import StringIO

import pytest
from django.apps import apps as django_apps
from django.contrib.sitemaps import Sitemap
from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from seo_suite.sitemaps import NewsSitemap, SeoSitemap
from seo_suite.sitemaps import explain as explain_module
from seo_suite.sitemaps.coverage import coverage, first_segment
from seo_suite.sitemaps.explain import ExplainReport, explain
from seo_suite.sitemaps.inspection import (
    HIDDEN_MARK,
    ReadOnlyViolation,
    Scope,
    TargetError,
    parse_target,
    read_only,
    walk,
)
from tests.testapp.models import Article, Event

pytestmark = pytest.mark.django_db

HAS_SEOPATH = django_apps.is_installed("seo_suite.contrib.seopath")
HAS_REDIRECTS = django_apps.is_installed("seo_suite.contrib.redirects")
needs_seopath = pytest.mark.skipif(not HAS_SEOPATH, reason="needs seo_suite.contrib.seopath")
needs_redirects = pytest.mark.skipif(not HAS_REDIRECTS, reason="needs seo_suite.contrib.redirects")

SECRET = "k7f3q9x2m4p8r1t6w3z5"
SECTIONS = {"articles": "tests.testapp.sitemaps.ArticleSitemap", "events": "tests.testapp.sitemaps.EventSitemap"}


def conf(**extra):
    return override_settings(
        SEO_SUITE={
            "CANONICAL_DOMAIN": "example.com",
            "DEFAULTS": {"robots": "index,follow"},
            "SITEMAPS": SECTIONS,
            **extra,
        }
    )


@pytest.fixture
def articles():
    Article.objects.bulk_create([Article(title=f"A{i}", slug=f"a{i}") for i in range(20)])
    return list(Article.objects.order_by("pk"))


def run(*args, **options) -> tuple[int, str, str]:
    from seo_suite.management.commands.seo_sitemap import Command

    out, err = StringIO(), StringIO()
    command = Command()
    call_command(command, *args, stdout=out, stderr=err, **options)
    return command.exit_code, out.getvalue(), err.getvalue()


def explain_path(path, **kwargs) -> ExplainReport:
    with read_only():
        return explain(parse_target(path, language=kwargs.pop("language", None)), Scope(**kwargs))


def section(report, name="articles"):
    return next(s for s in report.sections if s.name == name)


def verdict(report, rule, name="articles"):
    return [v for v in section(report, name).verdicts if v.rule == rule]


# -- small sitemap classes, registered under tests.test_sitemap_explain -----------------------------


class NoArticle5(SeoSitemap):
    def items(self):
        return Article.objects.all()

    def include_item(self, item):
        return item.slug != "a5"


class FindArticle(SeoSitemap):
    calls: list = []

    def items(self):
        return Article.objects.filter(title__startswith="A")

    def find_item(self, path):
        FindArticle.calls.append(path)
        slug = path.strip("/").rsplit("/", 1)[-1]
        return Article.objects.filter(slug=slug).first()


class BrokenFind(SeoSitemap):
    def items(self):
        return Article.objects.all()

    def find_item(self, path):
        raise RuntimeError("boom")


class Lastmod(SeoSitemap):
    lastmod_field = "updated_at"

    def items(self):
        return Article.objects.all()


class Images(SeoSitemap):
    def items(self):
        return Article.objects.all()

    def images(self, item):
        return [
            "/media/a.jpg",
            "/media/a.jpg",
            "javascript:alert(1)",
            "https://cdn.example.net/b.jpg?X-Amz-Signature=abc&X-Amz-Credential=k",
            "https://cdn.example.net/c.jpg",
        ]


class Canonical(SeoSitemap):
    exclude_cross_host_canonical = True

    def items(self):
        return Article.objects.all()


class Writes(SeoSitemap):
    def items(self):
        return Article.objects.all()

    def include_item(self, item):
        Article.objects.filter(pk=item.pk).update(title="changed")
        return True


class Raises(SeoSitemap):
    def items(self):
        raise RuntimeError("broken items")


class KeepNoindex(SeoSitemap):
    exclude_noindex = False

    def items(self):
        return Article.objects.all()


class Plain(Sitemap):
    def items(self):
        return ["/about/", "/contact/", "/privacy/"]

    def location(self, item):
        return item


class News(NewsSitemap):
    publication_name = "The Example Times"
    publication_date_field = "published_at"

    def items(self):
        from tests.testapp.models import NewsArticle

        return NewsArticle.objects.all()

    def find_item(self, path):
        from tests.testapp.models import NewsArticle

        return NewsArticle.objects.filter(slug=path.strip("/").rsplit("/", 1)[-1]).first()


def own(name, cls_name):
    return {name: f"tests.test_sitemap_explain.{cls_name}"}


# -- finding the item ------------------------------------------------------------------------------------


class TestFind:
    def test_scan_finds_the_item_and_its_page(self, articles):
        with conf():
            report = explain_path("/articles/a7/")
        found = section(report)
        assert found.found and found.listed and found.search == "scan"
        assert found.item == f"testapp.article:{articles[7].pk}"
        assert found.location == "https://example.com/articles/a7/"
        assert found.page == 1
        assert report.complete and report.listed

    def test_page_number_counts_keys_before_the_item(self, articles):
        with conf(SITEMAP_PAGE_SIZE=5):
            report = explain_path("/articles/a12/")
        assert section(report).page == 3

    def test_not_found_names_the_sections_searched(self, articles):
        with conf():
            report = explain_path("/nowhere/")
            code, out, _err = run("explain", "/nowhere/")
        assert not report.matches and report.complete
        assert code == 0
        assert "No section lists an item at this path." in out
        assert "Not in: articles, events (every item searched)." in out

    def test_find_item_is_preferred_to_the_scan(self, articles, monkeypatch):
        FindArticle.calls = []
        scanned = []
        monkeypatch.setattr(explain_module, "_scan", lambda *a, **k: scanned.append(1) or (None, None))
        with conf(SITEMAPS=own("articles", "FindArticle")):
            with CaptureQueriesContext(connection) as queries:
                report = explain_path("/articles/a3/")
        assert FindArticle.calls == ["/articles/a3/"] and not scanned
        found = section(report)
        assert found.search == "find_item" and found.listed and found.scanned == 0
        assert len(queries) < 15

    def test_find_item_outside_items_is_not_listed(self, articles):
        Article.objects.create(title="Z", slug="zz")
        with conf(SITEMAPS=own("articles", "FindArticle")):
            report = explain_path("/articles/zz/")
        found = section(report)
        assert not found.found and "does not list from" in found.notes[0]

    def test_find_item_that_raises_falls_back_to_the_scan(self, articles, caplog):
        with conf(SITEMAPS=own("articles", "BrokenFind")):
            report = explain_path("/articles/a2/")
        found = section(report)
        assert found.found and found.search == "scan" and "find_item() raised RuntimeError" in found.notes[0]

    def test_scan_stopped_by_max_seconds(self, articles, monkeypatch):
        seen = []
        matching = explain_module._matching_language

        def counting(*args):
            seen.append(1)
            return matching(*args)

        monkeypatch.setattr(explain_module, "CHUNK_SIZE", 5)
        monkeypatch.setattr(explain_module, "_matching_language", counting)
        monkeypatch.setattr(explain_module.time, "monotonic", lambda: 100.0 if len(seen) >= 5 else 0.0)
        with conf():
            report = explain_path("/articles/a19/", max_seconds=50)
        assert not report.complete and section(report).scanned == 5
        assert not section(report).found

    def test_scan_stopped_by_limit_exits_2(self, articles):
        with conf(), CaptureQueriesContext(connection) as queries:
            code, out, _err = run("explain", "/articles/a19/", "--limit", "5", "--section", "articles")
        assert code == 2
        assert "Not found in the first 5 item(s) of articles" in out and "find_item(path)" in out
        assert any("LIMIT 5" in q["sql"] for q in queries.captured_queries)  # no item past the limit is read

    def test_limit_that_reaches_the_item_finds_it(self, articles):
        with conf():
            code, out, _err = run("explain", "/articles/a4/", "--limit", "5", "--section", "articles")
        assert code == 0 and "LISTED" in out

    def test_a_failed_section_exits_1(self, articles, caplog):
        with conf(SITEMAPS={**own("broken", "Raises"), **SECTIONS}):
            code, out, _err = run("explain", "/articles/a1/")
        assert code == 1 and "Section broken failed" in out

    def test_an_unusable_section_is_reported(self, articles, caplog):
        with conf(SITEMAPS={"gone": "tests.test_sitemap_explain.DoesNotExist", **SECTIONS}):
            report = explain_path("/articles/a1/")
            code, out, _err = run("coverage")
        assert section(report, "gone").error and section(report).listed
        assert code == 1 and "Section gone" in out

    def test_plain_django_sitemap_and_list_items(self, articles):
        with conf(SITEMAPS=own("pages", "Plain")):
            report = explain_path("/about/")
            with read_only():
                counted = coverage(parse_target("/"))
        found = section(report, "pages")
        assert found.kind == "django" and found.listed and found.location.endswith("/about/")
        assert counted.sections[0].items == 3 and counted.sections[0].complete

    def test_walk_streams_lists_in_chunks(self):
        assert list(walk(list(range(7)), chunk_size=3)) == [[0, 1, 2], [3, 4, 5], [6]]
        sizes = iter([2, 1, 5])
        assert list(walk(list(range(6)), chunk_size=lambda: next(sizes))) == [[0, 1], [2], [3, 4, 5]]

    def test_broken_section_is_reported_and_the_others_still_run(self, articles, caplog):
        with conf(SITEMAPS={**own("broken", "Raises"), **SECTIONS}):
            report = explain_path("/articles/a1/")
        assert section(report, "broken").error == "RuntimeError: broken items"
        assert section(report).listed

    def test_i18n_language_from_the_path(self, articles):
        class I18n(SeoSitemap):
            i18n = True

            def items(self):
                return Article.objects.all()

        from django.utils import translation

        original = Article.get_absolute_url
        try:
            Article.get_absolute_url = lambda self: f"/{translation.get_language()}/articles/{self.slug}/"
            with conf(SITEMAPS={"articles": I18n}):
                report = explain_path("/ru/articles/a4/")
        finally:
            Article.get_absolute_url = original
        found = section(report)
        assert report.language == "ru" and found.language == "ru" and found.listed
        assert found.location == "https://example.com/ru/articles/a4/"

    def test_i18n_language_the_item_does_not_offer(self, articles):
        class EnglishOnly(SeoSitemap):
            i18n = True

            def items(self):
                return Article.objects.all()

            def get_languages_for_item(self, item):
                return ["en"]

        from django.utils import translation

        original = Article.get_absolute_url
        try:
            Article.get_absolute_url = lambda self: f"/{translation.get_language()}/articles/{self.slug}/"
            with conf(SITEMAPS={"articles": EnglishOnly}):
                report = explain_path("/ru/articles/a4/")
        finally:
            Article.get_absolute_url = original
        found = section(report)
        assert found.found and not found.listed and found.reason == "language"
        assert "does not offer 'ru'" in found.verdicts[0].message


# -- one verdict per rule ----------------------------------------------------------------------------------


class TestVerdicts:
    def test_include_item(self, articles):
        with conf(SITEMAPS=own("articles", "NoArticle5")):
            report = explain_path("/articles/a5/")
        found = section(report)
        assert not found.listed and found.reason == "include_item"
        (rule,) = verdict(report, "include_item")
        assert rule.outcome == "excluded" and "NoArticle5.include_item() returned False" in rule.message
        assert [v.rule for v in found.verdicts] == ["include_item"]

    def test_sitemap_exclude_names_the_pattern(self, articles):
        with conf(SITEMAP_EXCLUDE=["/search/", "/articles/a1*"]):
            report = explain_path("/articles/a11/")
        (rule,) = verdict(report, "sitemap_exclude")
        assert rule.outcome == "excluded" and "'/articles/a1*'" in rule.message
        assert section(report).reason == "sitemap_exclude"
        assert verdict(report, "noindex")[0].outcome == "not_reached"

    def test_also_matches_after_an_earlier_rule(self, articles):
        with conf(SITEMAPS=own("articles", "NoArticle5"), SITEMAP_EXCLUDE=["/articles/"]):
            report = explain_path("/articles/a5/")
        assert section(report).reason == "include_item"

    def test_noindex_names_the_global_layer(self, articles):
        with conf(DEFAULTS={"robots": "noindex"}):
            report = explain_path("/articles/a1/")
        (rule,) = verdict(report, "noindex")
        assert rule.outcome == "excluded" and rule.detail["set_by"] == "SEO_SUITE['DEFAULTS']"

    def test_noindex_names_the_site_layer(self, articles):
        with conf(SITE_DEFAULTS={None: {"robots": "noindex, follow"}}):
            report = explain_path("/articles/a1/")
        assert verdict(report, "noindex")[0].detail["set_by"].startswith("SEO_SUITE['SITE_DEFAULTS']")

    @needs_seopath
    def test_noindex_names_the_seopath_row(self, articles):
        from seo_suite.contrib.seopath.models import SeoPath

        row = SeoPath.objects.create(path="/articles/a2/", robots="noindex")
        with conf():
            report = explain_path("/articles/a2/")
        (rule,) = verdict(report, "noindex")
        assert rule.outcome == "excluded" and rule.detail["set_by"].startswith(f"SeoPath #{row.pk}")
        assert f"Change SeoPath #{row.pk}" in rule.hint
        assert report.seo_paths[0]["id"] == row.pk and report.seo_paths[0]["noindex"]

    def test_noindex_names_a_provider(self, articles):
        from seo_suite.metadata import SeoMetadata
        from seo_suite.providers import Provider
        from seo_suite.providers.registry import provider_registry

        class Robots(Provider):
            priority = 35

            def provide(self, context):
                return SeoMetadata.partial(robots="noindex")

        provider_registry.register(Robots(), name="tests.explain.robots")
        try:
            with conf():
                report = explain_path("/articles/a1/")
        finally:
            provider_registry.unregister("tests.explain.robots")
        assert "Robots (precedence 35)" in verdict(report, "noindex")[0].detail["set_by"]

    def test_noindex_listed_when_exclude_noindex_is_off(self, articles):
        with conf(SITEMAPS=own("articles", "KeepNoindex"), DEFAULTS={"robots": "noindex"}):
            report = explain_path("/articles/a1/")
        (rule,) = verdict(report, "noindex")
        assert rule.outcome == "warning" and "Submitted URL marked noindex" in rule.message
        assert section(report).listed

    @needs_seopath
    def test_canonical_points_elsewhere_with_target_problems(self, articles):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/articles/a3/", canonical="/articles/main/")
        SeoPath.objects.create(path="/articles/main/", robots="noindex")
        with conf():
            report = explain_path("/articles/a3/")
        (rule,) = verdict(report, "canonical")
        assert rule.outcome == "warning" and "points to /articles/main/" in rule.message
        assert "a SeoPath row marks it noindex" in rule.message
        assert section(report).location == "https://example.com/articles/main/"
        assert any(v.outcome == "info" for v in verdict(report, "listed"))

    @needs_seopath
    def test_cross_host_canonical(self, articles):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/articles/a3/", canonical="https://other.example/x/")
        with conf():
            listed = explain_path("/articles/a3/")
        with conf(SITEMAPS=own("articles", "Canonical")):
            excluded = explain_path("/articles/a3/")
        assert verdict(listed, "canonical")[0].outcome == "info" and section(listed).listed
        assert verdict(excluded, "canonical")[0].outcome == "excluded"
        assert section(excluded).reason == "cross_host_canonical"

    @needs_seopath
    def test_cross_host_canonical_after_noindex_is_not_reached(self, articles):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/articles/a3/", robots="noindex", canonical="https://other.example/x/")
        with conf(SITEMAPS=own("articles", "Canonical")):
            report = explain_path("/articles/a3/")
        assert section(report).reason == "noindex"
        assert verdict(report, "canonical")[0].outcome == "not_reached"

    def test_future_lastmod_without_time_zones(self, articles):
        Article.objects.filter(slug="a2").update(updated_at=timezone.now() + datetime.timedelta(days=2))
        with conf(SITEMAPS=own("articles", "Lastmod")), override_settings(USE_TZ=False):
            report = explain_path("/articles/a2/")
            with read_only():
                counted = coverage(parse_target("/"))
        assert verdict(report, "lastmod")[0].outcome == "warning"
        assert counted.sections[0].warnings["future_lastmod"] == 1 and not counted.sections[0].error

    def test_self_canonical(self, articles):
        with conf(DEFAULTS={"robots": "index,follow"}):
            report = explain_path("/articles/a3/")
        assert verdict(report, "canonical")[0].outcome == "pass"

    @needs_redirects
    def test_redirect_source(self, articles):
        from seo_suite.contrib.redirects.models import Redirect

        rule = Redirect.objects.create(source="/articles/a4/", target="/articles/a5/")
        with conf():
            report = explain_path("/articles/a4/")
        assert report.redirect.outcome == "warning" and f"rule #{rule.pk}" in report.redirect.message
        assert verdict(report, "redirect")[0].outcome == "warning"

    def test_redirect_not_checked_without_the_app(self, articles, monkeypatch):
        real = django_apps.is_installed
        monkeypatch.setattr(
            django_apps, "is_installed", lambda name: False if name == "seo_suite.contrib.redirects" else real(name)
        )
        with conf():
            report = explain_path("/articles/a4/")
        assert report.redirect.outcome == "not_checked" and "not installed" in report.redirect.message

    def test_robots_txt_disallow(self, articles):
        from seo_suite.models import RobotsTxt

        robots = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /articles/a6/\n")
        robots.activate()
        with conf():
            report = explain_path("/articles/a6/")
        assert report.robots_txt.outcome == "warning"
        assert verdict(report, "robots_txt")[0].outcome == "warning"

    def test_lastmod_value_field_and_future(self, articles):
        now = timezone.now()
        Article.objects.filter(slug="a1").update(updated_at=now - datetime.timedelta(days=1))
        Article.objects.filter(slug="a2").update(updated_at=now + datetime.timedelta(days=3))
        with conf(SITEMAPS=own("articles", "Lastmod")):
            past = explain_path("/articles/a1/")
            future = explain_path("/articles/a2/")
        (rule,) = verdict(past, "lastmod")
        assert rule.outcome == "pass" and rule.detail["source"] == "field 'updated_at'"
        assert verdict(future, "lastmod")[0].outcome == "warning"
        assert "future" in verdict(future, "lastmod")[0].message

    def test_images_emitted_and_rejected(self, articles):
        with conf(SITEMAPS=own("articles", "Images")):
            report = explain_path("/articles/a1/")
        rules = verdict(report, "images")
        assert rules[0].outcome == "warning"
        assert rules[0].detail["emitted"] == ["https://example.com/media/a.jpg", "https://cdn.example.net/c.jpg"]
        reasons = {item["reason"] for item in rules[0].detail["rejected"]}
        assert reasons == {"duplicate", "scheme 'javascript'", "signed, expiring URL: serve it from an unsigned path"}
        # The signature is never printed.
        assert all("X-Amz" not in item["value"] for item in rules[0].detail["rejected"])
        assert "cdn.example.net" in rules[1].message

    def test_videos_only_when_the_section_opts_in(self, articles):
        from tests.testapp.models import ArticleVideo

        ArticleVideo.objects.create(
            article=articles[1], title="Clip", description="A clip.", thumbnail="https://example.com/t.jpg",
            player_url="https://example.com/player/1",
        )  # fmt: skip
        with conf():
            plain = explain_path("/articles/a1/")
        with conf(SITEMAPS={"articles": "tests.test_sitemap_videos.ArticleVideoSitemap"}):
            opted = explain_path("/articles/a1/")
            other = explain_path("/articles/a2/")
        assert not verdict(plain, "videos")
        assert verdict(opted, "videos")[0].message == "videos: 1 entry emitted."
        assert verdict(other, "videos")[0].outcome == "info"

    def test_news_section_lists_only_its_window(self):
        from tests.testapp.models import NewsArticle

        now = timezone.now()
        NewsArticle.objects.create(title="Fresh", slug="fresh", published_at=now - datetime.timedelta(hours=1))
        NewsArticle.objects.create(title="Old", slug="old", published_at=now - datetime.timedelta(days=5))
        with conf(SITEMAPS=own("news", "News")):
            fresh = explain_path("/news/fresh/")
            old = explain_path("/news/old/")
            with read_only():
                counted = coverage(parse_target("/"))
        assert section(fresh, "news").listed
        assert verdict(fresh, "news", "news")[0].message == "news: 1 entry emitted."
        assert not section(old, "news").found and "does not list from" in section(old, "news").notes[0]
        assert counted.sections[0].items == 1

    @needs_seopath
    def test_seopath_rows_without_an_item(self):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/landing/", title="Landing")
        with conf():
            report = explain_path("/landing/")
        assert not report.matches and report.seo_paths[0]["title"] == "Landing"

    def test_guard(self, articles):
        with conf(INDEXING_GUARD=True):
            code, out, _err = run("explain", "/articles/a1/")
        assert code == 0 and "indexing guard is on" in out


# -- the command ---------------------------------------------------------------------------------------------


class TestCommand:
    def test_json_schema(self, articles):
        with conf():
            code, out, _err = run("explain", "https://example.com/articles/a1/", "--json")
        data = json.loads(out)
        assert code == 0
        assert set(data) >= {
            "schema", "path", "domain", "site_id", "language", "guarded", "listed", "complete", "sections",
            "hidden_skipped", "redirect", "robots_txt", "seo_paths", "not_answered",
        }  # fmt: skip
        assert data["schema"] == 1 and data["listed"] is True
        found = data["sections"][0]
        assert set(found) >= {"name", "found", "listed", "reason", "location", "page", "item", "verdicts"}
        assert set(found["verdicts"][0]) == {"rule", "outcome", "message", "hint", "detail"}

    @pytest.mark.parametrize(
        ("url", "message"),
        [
            ("https://evil.example/articles/a1/", "unknown host evil.example"),
            ("ftp://example.com/x/", "only http(s)"),
            ("articles/a1/", "starting with '/'"),
            ("/" + "x" * 2050, "longer than 2048"),
            ("https://user:pw@example.com/x/", "no credentials"),
        ],
    )
    def test_bad_input_exits_1(self, url, message):
        with conf():
            code, out, err = run("explain", url)
        assert code == 1 and message in err and out == ""

    def test_unknown_language_and_section(self):
        with conf():
            assert run("explain", "/x/", "--language", "xx")[0] == 1
            code, _out, err = run("explain", "/x/", "--section", "nope")
        assert code == 1 and "no usable section 'nope'" in err

    def test_quiet(self, articles):
        with conf():
            assert run("explain", "/articles/a1/", verbosity=0)[1:] == ("", "")

    def test_read_only_every_query_is_a_read(self, articles):
        with conf(), CaptureQueriesContext(connection) as queries:
            assert run("explain", "/articles/a1/")[0] == 0
            assert run("coverage")[0] == 0
        assert queries.captured_queries
        assert all(
            q["sql"].lstrip().upper().startswith(("SELECT", "SAVEPOINT", "RELEASE")) for q in queries.captured_queries
        )

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("action", ["explain", "coverage"])
    def test_a_write_by_project_code_is_refused(self, action):
        Article.objects.create(title="A", slug="a1")
        args = ("explain", "/articles/a1/") if action == "explain" else ("coverage",)
        with conf(SITEMAPS=own("articles", "Writes")):
            code, _out, err = run(*args)
        assert code == 1 and "read-only" in err
        assert not Article.objects.filter(title="changed").exists()

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("action", ["explain", "coverage"])
    def test_a_write_by_a_provider_fails_although_it_is_caught(self, action):
        from seo_suite.metadata import SeoMetadata
        from seo_suite.providers import Provider
        from seo_suite.providers.registry import provider_registry

        class Writing(Provider):
            priority = 35

            def provide(self, context):
                Article.objects.filter(slug="a1").update(title="changed")
                return SeoMetadata.partial()

        Article.objects.create(title="A", slug="a1")
        provider_registry.register(Writing(), name="tests.explain.writing")
        args = ("explain", "/articles/a1/") if action == "explain" else ("coverage",)
        try:
            with conf():
                code, _out, err = run(*args)
        finally:
            provider_registry.unregister("tests.explain.writing")
        assert code == 1 and "read-only" in err
        assert not Article.objects.filter(title="changed").exists()

    @pytest.mark.django_db(transaction=True)
    def test_a_cache_table_name_inside_another_table_name_lets_no_write_through(self):
        Article.objects.create(title="A", slug="a1")
        caches = {
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
            "db": {"BACKEND": "django.core.cache.backends.db.DatabaseCache", "LOCATION": "article"},
        }
        with conf(SITEMAPS=own("articles", "Writes")), override_settings(CACHES=caches):
            code, _out, err = run("explain", "/articles/a1/")
        assert code == 1 and "read-only" in err
        assert not Article.objects.filter(title="changed").exists()

    def test_read_only_guard_lets_writes_to_the_cache_table_through(self):
        caches = {"db": {"BACKEND": "django.core.cache.backends.db.DatabaseCache", "LOCATION": "seo_cache_tbl"}}
        quoted = connection.ops.quote_name("seo_cache_tbl")
        with override_settings(CACHES=caches), read_only() as guard:
            with pytest.raises(Exception) as caught, connection.cursor() as cursor:
                cursor.execute(f"DELETE FROM {quoted} WHERE cache_key = %s", ["x"])  # no such table here
        assert not isinstance(caught.value, ReadOnlyViolation) and not guard.violations

    def test_read_only_guard_lets_reads_through(self):
        with read_only():
            assert Article.objects.count() == 0
            with pytest.raises(ReadOnlyViolation):
                Article.objects.create(title="x", slug="x")


# -- hidden sections -------------------------------------------------------------------------------------------


class TestHidden:
    hidden = {"secret_path": SECRET, "sections": ["events"]}

    def test_hidden_sections_are_skipped_without_show_hidden(self, articles):
        Event.objects.create(slug="e1")
        with conf(SITEMAP_HIDDEN=self.hidden):
            code, out, _err = run("explain", "/events/e1/")
            assert run("explain", "/events/e1/", "--section", "events")[0] == 1
        assert code == 0 and "1 hidden section(s) not searched (add --show-hidden)" in out
        assert SECRET not in out

    def test_show_hidden_searches_them_and_prints_the_path(self, articles):
        Event.objects.create(slug="e1")
        with conf(SITEMAP_HIDDEN=self.hidden):
            code, out, _err = run("explain", "/events/e1/", "--show-hidden")
        assert code == 0 and "Section events (hidden, served at /" in out and SECRET in out

    @needs_seopath
    def test_a_value_naming_the_secret_is_redacted(self, articles):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/articles/a1/", canonical=f"/{SECRET}/x/")
        with conf(SITEMAP_HIDDEN=self.hidden):
            _code, out, _err = run("explain", "/articles/a1/", "--json")
            _code, cov, _err = run("coverage", "--format", "jsonl", "--all-urls")
        assert SECRET not in out and HIDDEN_MARK in out
        assert SECRET not in cov

    def test_segments_under_the_secret_are_redacted(self, articles):
        original = Article.get_absolute_url
        try:
            Article.get_absolute_url = lambda self: f"/{SECRET}/{self.slug}/"
            with conf(SITEMAP_HIDDEN=self.hidden, SITEMAP_EXCLUDE=[f"/{SECRET}/a1"]):
                _code, out, _err = run("coverage", "--format", "json")
                text = run("coverage")[1]
        finally:
            Article.get_absolute_url = original
        assert SECRET not in out and SECRET not in text and HIDDEN_MARK in out

    def test_admin_never_searches_hidden_sections(self, client, staff, articles):
        Event.objects.create(slug="e1")
        client.force_login(staff("view_robotstxt"))
        with conf(SITEMAP_HIDDEN=self.hidden):
            body = client.get(TestAdmin.url, {"url": "/events/e1/"}).content.decode()
        assert SECRET not in body and "No section lists an item at this path." in body


# -- coverage ----------------------------------------------------------------------------------------------------


class TestCoverage:
    def target(self):
        return parse_target("/")

    def test_counts_by_reason_with_examples_and_segments(self, articles):
        with conf(SITEMAP_EXCLUDE=["/articles/a1*"], SITEMAPS=own("articles", "NoArticle5")):
            with read_only():
                report = coverage(self.target(), examples=2)
        (sec,) = report.sections
        assert sec.items == 20 and sec.urls == 20 and sec.complete and report.complete
        assert sec.reasons == {"listed": 8, "sitemap_exclude": 11, "include_item": 1}
        assert sec.examples["sitemap_exclude"] == ["/articles/a1/", "/articles/a10/"]
        assert sec.segments["sitemap_exclude"] == {"/articles/": 11}

    def test_warnings_on_listed_urls(self, articles):
        Article.objects.filter(slug="a2").update(updated_at=timezone.now() + datetime.timedelta(days=2))
        with conf(SITEMAPS=own("articles", "KeepNoindex"), DEFAULTS={"robots": "noindex"}):
            with read_only():
                report = coverage(self.target())
        assert report.sections[0].warnings["listed_noindex"] == 20
        assert report.sections[0].warnings["future_lastmod"] == 1

    def test_limit_stops_with_exit_2(self, articles):
        with conf():
            code, out, _err = run("coverage", "--limit", "5")
            one = run("coverage", "--limit", "1", "--format", "json")[1]
        assert code == 2 and "PARTIAL: stopped by --limit" in out and "5 item(s)" in out
        assert json.loads(one)["totals"]["items"] == 1

    def test_limit_equal_to_the_items_is_complete(self, articles):
        with conf():
            code, out, _err = run("coverage", "--limit", "20")
        assert code == 0 and "PARTIAL" not in out

    def test_progress_on_stderr(self, articles):
        with conf():
            code, _out, err = run("coverage", verbosity=2)
        assert code == 0 and "section articles: 20 item(s), done" in err

    def test_jsonl_streams_one_line_per_url_then_the_summary(self, articles):
        with conf(SITEMAP_EXCLUDE=["/articles/a1/"]):
            code, out, _err = run("coverage", "--format", "jsonl")
        lines = [json.loads(line) for line in out.splitlines()]
        assert code == 0
        assert lines[0] == {
            "kind": "url", "section": "articles", "path": "/articles/a1/", "language": None,
            "status": "sitemap_exclude", "warnings": [],
        }  # fmt: skip
        assert lines[-1]["kind"] == "summary" and lines[-1]["totals"]["reasons"] == {"listed": 19, "sitemap_exclude": 1}
        assert len(lines) == 2

    def test_json_and_text(self, articles):
        with conf():
            code, out, _err = run("coverage", "--format", "json", "--section", "articles")
            text = run("coverage")[1]
        assert code == 0 and json.loads(out)["totals"]["urls"] == 20
        assert "Sitemap coverage on example.com: 20 item(s), 20 URL(s): 20 listed, 0 left out" in text

    def test_guard(self, articles):
        with conf(INDEXING_GUARD=True):
            code, out, _err = run("coverage")
        assert code == 0 and "indexing guard is on" in out

    def test_failed_section_exits_1(self, articles):
        with conf(SITEMAPS={**own("broken", "Raises"), **SECTIONS}):
            code, out, _err = run("coverage")
        assert code == 1 and "failed: RuntimeError: broken items" in out and "Section articles" in out

    def test_first_segment(self):
        assert first_segment("/blog/2024/x/") == "/blog/"
        assert first_segment("/about") == "/"
        assert first_segment(None) == "(none)"


# -- target parsing ----------------------------------------------------------------------------------------------


class TestTarget:
    def test_full_url_is_cut_to_its_decoded_path(self):
        with conf():
            target = parse_target("https://EXAMPLE.com/caf%C3%A9/?p=1#frag")
        assert target.path == "/café/?p=1" and target.domain == "example.com"

    def test_unknown_host_with_site_is_refused(self):
        with conf():
            with pytest.raises(TargetError):
                parse_target("https://anything.test/x/", site_id=1)

    def test_allowed_hosts(self):
        with conf(CANONICAL_DOMAIN=None), override_settings(ALLOWED_HOSTS=[".example.org"]):
            assert parse_target("https://www.example.org/x/").domain == "www.example.org"
            with pytest.raises(TargetError):
                parse_target("https://example.net/x/")


# -- the admin page -------------------------------------------------------------------------------------------------


@pytest.fixture
def staff(django_user_model):
    def make(*codenames, staff=True, superuser=False):
        from django.contrib.auth.models import Permission

        name = f"u{'-'.join(codenames)}{staff}{superuser}"
        user = django_user_model.objects.create_user(name, password="pw", is_staff=staff, is_superuser=superuser)
        user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
        return user

    return make


class TestAdmin:
    url = "/admin/seo_suite/robotstxt/sitemap-explain/"

    def test_anonymous_goes_to_login(self, client):
        response = client.get(self.url)
        assert response.status_code == 302 and "/admin/login/" in response["Location"]

    def test_non_staff_goes_to_login(self, client, staff):
        client.force_login(staff("view_robotstxt", staff=False))
        response = client.get(self.url)
        assert response.status_code == 302 and "/admin/login/" in response["Location"]

    def test_staff_without_permission_is_refused(self, client, staff):
        client.force_login(staff())
        assert client.get(self.url).status_code == 403

    def test_report_is_escaped(self, client, staff, articles):
        client.force_login(staff("view_robotstxt"))
        with conf(SITEMAP_EXCLUDE=["/articles/<script>"]):
            response = client.get(self.url, {"url": "/articles/a1/<script>alert(1)</script>"})
            listed = client.get(self.url, {"url": "/articles/a1/"})
        body = response.content.decode()
        assert response.status_code == 200 and "<script>alert(1)" not in body and "&lt;script&gt;" in body
        assert "listed as" in listed.content.decode() and "example.com/articles/a1/" in listed.content.decode()

    @needs_seopath
    def test_seopath_title_is_escaped(self, client, staff):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/x/", title="<script>alert(1)</script>")
        client.force_login(staff("view_robotstxt", "view_seopath"))
        with conf():
            body = client.get(self.url, {"url": "/x/"}).content.decode()
        assert "<script>alert(1)" not in body and "&lt;script&gt;alert(1)" in body

    def test_bad_host_is_an_error_message(self, client, staff):
        client.force_login(staff("view_robotstxt"))
        with conf():
            body = client.get(self.url, {"url": "https://evil.example/"}).content.decode()
        assert "unknown host evil.example" in body

    def test_changelist_links_to_the_page(self, client, staff):
        client.force_login(staff("view_robotstxt"))
        body = client.get("/admin/seo_suite/robotstxt/").content.decode()
        assert self.url in body


@needs_seopath
class TestAdminPermissions:
    """The admin page shows a rule table's rows and labels only to users who may view that table."""

    url = TestAdmin.url

    @pytest.fixture
    def rules(self, articles):
        from seo_suite.contrib.seopath.models import SeoPath

        path_rule = SeoPath.objects.create(path="/articles/a1/", robots="noindex", title="Path rule title")
        SeoPath.objects.create(path="/articles/main/", robots="noindex")
        SeoPath.objects.create(path="/articles/a2/", canonical="/articles/main/")
        redirect_id = None
        if HAS_REDIRECTS:
            from seo_suite.contrib.redirects.models import Redirect

            redirect_id = Redirect.objects.create(source="/articles/a3/", target="/articles/a4/", status=301).pk
        return path_rule.pk, redirect_id

    def get(self, client, user, path):
        client.force_login(user)
        with conf(SITEMAP_HIDDEN={"secret_path": SECRET, "sections": ["events"]}):
            return client.get(self.url, {"url": path}).content.decode()

    def test_robots_permission_only_shows_no_rule(self, client, staff, rules):
        path_rule, redirect_id = rules
        user = staff("view_robotstxt")
        body = self.get(client, user, "/articles/a1/")
        assert f"SeoPath #{path_rule}" not in body and "Path rule title" not in body
        assert "a path rule (you may not view these rules)" in body and "noindex" in body
        assert "a SeoPath row" not in self.get(client, user, "/articles/a2/")
        if redirect_id is not None:
            redirected = self.get(client, user, "/articles/a3/")
            assert f"rule #{redirect_id}" not in redirected and "you may not view redirect rules" in redirected
        assert SECRET not in body

    def test_path_rule_permission_shows_path_rules_only(self, client, staff, rules):
        path_rule, redirect_id = rules
        user = staff("view_robotstxt", "view_seopath")
        body = self.get(client, user, "/articles/a1/")
        assert f"SeoPath #{path_rule}" in body and "Path rule title" in body
        if redirect_id is not None:
            assert f"rule #{redirect_id}" not in self.get(client, user, "/articles/a3/")

    @needs_redirects
    def test_redirect_permission_shows_redirects_only(self, client, staff, rules):
        path_rule, redirect_id = rules
        user = staff("view_robotstxt", "view_redirect")
        assert f"rule #{redirect_id}" in self.get(client, user, "/articles/a3/")
        assert f"SeoPath #{path_rule}" not in self.get(client, user, "/articles/a1/")

    def test_superuser_sees_every_rule_but_never_the_hidden_secret(self, client, staff, rules):
        path_rule, redirect_id = rules
        Event.objects.create(slug="e1")
        user = staff(superuser=True)
        body = self.get(client, user, "/articles/a1/")
        assert f"SeoPath #{path_rule}" in body and "Path rule title" in body
        if redirect_id is not None:
            assert f"rule #{redirect_id}" in self.get(client, user, "/articles/a3/")
        hidden = self.get(client, user, "/events/e1/")
        assert SECRET not in body and SECRET not in hidden
        assert "No section lists an item at this path." in hidden

    def test_command_output_keeps_its_own_rules(self, rules):
        path_rule, _redirect_id = rules
        Event.objects.create(slug="e1")
        with conf(SITEMAP_HIDDEN={"secret_path": SECRET, "sections": ["events"]}):
            out = run("explain", "/articles/a1/")[1]
            hidden = run("explain", "/events/e1/", "--show-hidden")[1]
        assert f"SeoPath #{path_rule}" in out and SECRET in hidden
