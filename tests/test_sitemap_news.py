"""News sitemaps: opt-in section type, Google's tags, the two-day window in SQL, languages, checks."""

import datetime
import logging
import types
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from django.core import checks
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from seo_suite import preferences
from seo_suite.sitemaps import (
    MAX_NEWS_URLS,
    NEWS_NAMESPACE,
    NewsSitemap,
    SeoSitemap,
    SitemapNews,
    SitemapVideo,
    google_news_language,
)
from seo_suite.sitemaps.render import render_section_page, render_urlset
from tests.testapp.models import Article, ArticleVideo, Event, NewsArticle

pytestmark = pytest.mark.django_db

_SITE = types.SimpleNamespace(domain="example.com", name="example.com")
_NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9", "news": NEWS_NAMESPACE[1]}


def _ago(**delta):
    return timezone.now() - datetime.timedelta(**delta)


def _article(slug, published, *, title=None):
    return NewsArticle.objects.create(title=title or f"Title {slug}", slug=slug, published_at=published)


# A fixed clock for window tests that compare dates: noon in the default time zone.
_NOON = timezone.make_aware(datetime.datetime(2026, 12, 15, 12, 0))


def _fixed_bounds(self):
    return _NOON - self.news_window, _NOON


def _sitemap(items=None, **attrs):
    body = {
        "items": lambda self: (
            (items() if callable(items) else items) if items is not None else NewsArticle.objects.all()
        ),
        "publication_name": "The Example Times",
        "publication_date_field": "published_at",
        **attrs,
    }
    return type("_NewsSitemap", (NewsSitemap,), body)()


def _urls(sitemap, page=1):
    return sitemap.get_urls(page=page, site=_SITE, protocol="https")


def _render(sitemap, page=1):
    return render_section_page(sitemap, page, _SITE, "https").content


def _parse(xml):
    return ET.fromstring(xml.encode())


def _slugs(urls):
    return [url["location"].rstrip("/").rsplit("/", 1)[1] for url in urls]


# The sitemap template before news entries existed (images and video), kept to prove that a
# site without a news section gets byte-for-byte the same file, namespaces included.
_TEMPLATE_BEFORE_NEWS = (Path(__file__).parent / "sitemap_template_before_news.xml").read_text()


def _render_before_news(urls, namespaces):
    from django.template import engines

    return engines["django"].from_string(_TEMPLATE_BEFORE_NEWS).render({"urlset": urls, "namespaces": namespaces})


class TestUnchangedWithoutNews:
    """Installing the version with news sitemaps changes no sitemap of a site without a news section."""

    def _urls(self):
        article = Article.objects.create(
            title="A", slug="a", updated_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        )
        ArticleVideo.objects.create(article=article, title="T", description="D", thumbnail="t.jpg", file="v.mp4")
        sitemap = type(
            "_Plain",
            (SeoSitemap,),
            {
                "items": lambda self: Article.objects.all(),
                "images": lambda self, item: ["/a.jpg"],
                "videos": lambda self, item: [row.sitemap_video() for row in item.videos.all()],
                "i18n": True,
                "languages": ["en", "th"],
                "alternates": True,
            },
        )()
        return _urls(sitemap)

    def test_package_views_byte_for_byte(self):
        from seo_suite.sitemaps.entries import namespaces_for

        urls = self._urls()
        assert all("news" not in url for url in urls)
        namespaces = namespaces_for(urls)
        assert ("news", NEWS_NAMESPACE[1]) not in namespaces
        assert render_urlset(urls) == _render_before_news(urls, namespaces)

    def test_django_views_byte_for_byte(self):
        from django.template.loader import render_to_string

        urls = self._urls()
        rendered = render_to_string("seo_suite/sitemap.xml", {"urlset": urls, "namespaces": None})
        assert "sitemap-news" not in rendered
        assert rendered == _render_before_news(urls, None)

    def test_seo_sitemap_has_no_news_step(self):
        assert "news" not in dict(SeoSitemap._seo_entry_collectors)
        assert "news" in dict(NewsSitemap._seo_entry_collectors)


class TestTags:
    def test_required_tags(self):
        _article("a", _ago(hours=1), title="Rates rise")
        root = _parse(_render(_sitemap()))
        news = root.find("s:url/news:news", _NS)
        assert [child.tag.split("}")[1] for child in news] == ["publication", "publication_date", "title"]
        publication = news.find("news:publication", _NS)
        assert [child.tag.split("}")[1] for child in publication] == ["name", "language"]
        assert publication.find("news:name", _NS).text == "The Example Times"
        assert publication.find("news:language", _NS).text == "en"
        assert news.find("news:title", _NS).text == "Rates rise"
        assert news.find("news:publication_date", _NS).text.endswith("+00:00")

    def test_namespace_declared_once(self):
        for slug in "abc":
            _article(slug, _ago(hours=1))
        xml = _render(_sitemap())
        assert xml.count(f'xmlns:news="{NEWS_NAMESPACE[1]}"') == 1
        assert len(_parse(xml).findall("s:url/news:news", _NS)) == 3

    def test_django_views_declare_news_once(self, rf):
        from django.contrib.sitemaps import views

        for slug in "ab":
            _article(slug, _ago(hours=1))
        response = views.sitemap(
            rf.get("/sitemap.xml"), sitemaps={"news": _sitemap()}, template_name="seo_suite/sitemap.xml"
        )
        response.render()
        content = response.content.decode()
        assert content.count("xmlns:news=") == 1
        assert len(_parse(content).findall("s:url/news:news", _NS)) == 2

    def test_deprecated_tags_are_never_written(self):
        _article("a", _ago(hours=1))
        xml = _render(_sitemap())
        for tag in ("keywords", "genres", "stock_tickers", "access"):
            assert f"news:{tag}" not in xml

    def test_url_dict_value(self):
        published = _ago(hours=3).replace(microsecond=0)
        _article("a", published, title="T")
        (url,) = _urls(_sitemap())
        assert url["news"] == [
            SitemapNews(
                publication_name="The Example Times", language="en", publication_date=published.isoformat(), title="T"
            )
        ]

    def test_hostile_text_stays_escaped(self):
        _article("a", _ago(hours=1), title='</news:title><x a="1">&amp;')
        xml = _render(_sitemap(publication_name="A & B <Times>"))
        root = _parse(xml)
        assert root.find("s:url/news:news/news:title", _NS).text == '</news:title><x a="1">&amp;'
        assert root.find("s:url/news:news/news:publication/news:name", _NS).text == "A & B <Times>"

    def test_images_and_videos_combine_with_news(self):
        _article("a", _ago(hours=1))
        video = SitemapVideo(
            thumbnail_loc="/t.jpg", title="V", description="D", content_loc="https://cdn.example.net/v.mp4"
        )
        sitemap = _sitemap(images=lambda self, item: ["/a.jpg"], videos=lambda self, item: [video])
        root = _parse(_render(sitemap))
        url = root.find("s:url", _NS)
        names = [child.tag.split("}")[1] for child in url]
        assert names == ["loc", "image", "video", "news"]


class TestWindow:
    def test_47_hours_listed_49_not_future_not(self):
        _article("h47", _ago(hours=47))
        _article("h49", _ago(hours=49))
        _article("future", _ago(hours=-1))
        _article("none", None)
        assert _slugs(_urls(_sitemap())) == ["h47"]

    def test_newest_first_whatever_the_ordering_of_items(self):
        _article("old", _ago(hours=30))
        _article("new", _ago(hours=1))
        _article("mid", _ago(hours=10))
        sitemap = _sitemap(lambda: NewsArticle.objects.order_by("pk"))
        assert _slugs(_urls(sitemap)) == ["new", "mid", "old"]

    def test_shorter_window(self):
        _article("h5", _ago(hours=5))
        _article("h20", _ago(hours=20))
        assert _slugs(_urls(_sitemap(news_window=datetime.timedelta(hours=12)))) == ["h5"]

    def test_1001_recent_articles_make_two_pages(self):
        published = _ago(hours=1)
        NewsArticle.objects.bulk_create(
            [NewsArticle(title=f"T{n}", slug=f"s{n}", published_at=published) for n in range(MAX_NEWS_URLS + 1)]
        )
        sitemap = _sitemap()
        pages = sitemap._seo_pages()
        assert pages.num_pages == 2
        assert len(_urls(sitemap, 1)) == MAX_NEWS_URLS
        assert len(_urls(sitemap, 2)) == 1

    def test_i18n_page_holds_limit_per_language(self):
        assert _sitemap(i18n=True, languages=["en", "th"])._seo_per_page() == MAX_NEWS_URLS // 2

    def test_list_items_are_filtered_in_python(self):
        def item(slug, published):
            return types.SimpleNamespace(slug=slug, published_at=published, get_absolute_url=lambda: f"/n/{slug}/")

        items = [
            item("old", _NOON - datetime.timedelta(days=3)),
            item("new", _NOON - datetime.timedelta(hours=2)),
            item("mid", _NOON - datetime.timedelta(hours=20)),
            item("today", _NOON.date()),  # midnight: after "mid"
            item("day-before-yesterday", (_NOON - datetime.timedelta(days=2)).date()),
            item("iso", (_NOON - datetime.timedelta(hours=5)).isoformat()),
            item("future", _NOON + datetime.timedelta(hours=1)),
            item("undated", None),
        ]
        sitemap = _sitemap(items, news_title=lambda self, item: item.slug, news_window_bounds=_fixed_bounds)
        assert _slugs(_urls(sitemap)) == ["new", "iso", "today", "mid", "day-before-yesterday"]

    def test_list_and_queryset_agree_on_dates(self):
        Event.objects.create(slug="e", modified=(_NOON - datetime.timedelta(days=2)).date())
        queryset = _sitemap(
            lambda: Event.objects.all(),
            publication_date_field="modified",
            lastmod_field=None,
            news_window_bounds=_fixed_bounds,
        )
        listed = _sitemap(
            lambda: list(Event.objects.all()),
            publication_date_field="modified",
            lastmod_field=None,
            news_window_bounds=_fixed_bounds,
        )
        assert len(_urls(queryset)) == len(_urls(listed)) == 1

    def test_list_hook_failures_leave_only_that_item_out(self, caplog):
        def published(self, item):
            if item.slug == "boom":
                raise RuntimeError("boom")
            return "yesterday" if item.slug == "bad" else _NOON - datetime.timedelta(hours=1)

        items = [
            types.SimpleNamespace(slug=slug, get_absolute_url=lambda s=slug: f"/n/{s}/")
            for slug in ("boom", "bad", "ok")
        ]
        sitemap = _sitemap(
            items,
            news_publication_date=published,
            news_title=lambda self, item: item.slug,
            news_window_bounds=_fixed_bounds,
        )
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _slugs(_urls(sitemap)) == ["ok"]
        assert "boom" in caplog.text and "publication date is not a date" in caplog.text

    def test_sliced_and_combined_querysets_are_filtered_in_python(self):
        _article("a", _ago(hours=1))
        _article("b", _ago(hours=2))
        _article("old", _ago(days=4))
        sliced = _sitemap(lambda: NewsArticle.objects.order_by("pk")[:3])
        assert _slugs(_urls(sliced)) == ["a", "b"]
        combined = _sitemap(
            lambda: NewsArticle.objects.filter(slug="a").union(NewsArticle.objects.filter(slug__in=["b", "old"]))
        )
        assert _slugs(_urls(combined)) == ["a", "b"]

    @pytest.mark.parametrize("field", ["nope", "title", "author__published_at"])
    def test_unusable_date_field_lists_nothing_and_logs(self, field, caplog):
        _article("a", _ago(hours=1))
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            assert _urls(_sitemap(publication_date_field=field)) == []
            assert _render(_sitemap(publication_date_field=field)).count("<url>") == 0
        assert "is not a date field" in caplog.text

    def test_date_field_counts_whole_days(self):
        day_before_yesterday = (_NOON - datetime.timedelta(days=2)).date()
        Event.objects.create(slug="edge", modified=day_before_yesterday)
        Event.objects.create(slug="out", modified=day_before_yesterday - datetime.timedelta(days=1))
        sitemap = _sitemap(
            lambda: Event.objects.all(),
            publication_date_field="modified",
            lastmod_field=None,
            news_window_bounds=_fixed_bounds,
        )
        assert [url["location"].rsplit("/", 2)[1] for url in _urls(sitemap)] == ["edge"]

    def test_date_field_without_use_tz(self, settings):
        settings.USE_TZ = False
        today = datetime.date.today()
        Event.objects.create(slug="today", modified=today)
        Event.objects.create(slug="old", modified=today - datetime.timedelta(days=4))
        sitemap = _sitemap(lambda: Event.objects.all(), publication_date_field="modified", lastmod_field=None)
        assert [url["location"].rsplit("/", 2)[1] for url in _urls(sitemap)] == ["today"]

    def test_date_field(self):
        today = timezone.localdate()
        Event.objects.create(slug="today", modified=today)
        Event.objects.create(slug="old", modified=today - datetime.timedelta(days=5))
        sitemap = _sitemap(lambda: Event.objects.all(), publication_date_field="modified", lastmod_field=None)
        (url,) = _urls(sitemap)
        assert url["location"].endswith("/events/today/")
        assert url["news"][0].publication_date == today.isoformat()

    def test_without_use_tz(self, settings):
        settings.USE_TZ = False
        now = datetime.datetime.now()
        NewsArticle.objects.create(title="T", slug="naive", published_at=now - datetime.timedelta(hours=1))
        NewsArticle.objects.create(title="T", slug="stale", published_at=now - datetime.timedelta(days=3))
        assert _slugs(_urls(_sitemap())) == ["naive"]

    def test_no_date_field_lists_nothing_and_reads_nothing(self, django_assert_num_queries):
        _article("a", _ago(hours=1))
        _urls(_sitemap())  # warm: the sites app caches the Site lookup
        with django_assert_num_queries(0):
            assert _urls(_sitemap(publication_date_field=None)) == []

    def test_lastmod_of_the_index_covers_the_window_only(self):
        old = NewsArticle.objects.create(title="o", slug="o", published_at=_ago(days=5))
        old.updated_at = timezone.now()
        old.save()
        recent = NewsArticle.objects.create(title="r", slug="r", published_at=_ago(hours=1))
        recent.updated_at = _ago(hours=1)
        recent.save()
        assert _sitemap(lastmod_field="updated_at").get_latest_lastmod() == recent.updated_at


class TestQueries:
    """The window is one index range: the page adds no query to the same section filtered by hand."""

    def _seed(self):
        NewsArticle.objects.bulk_create(
            [NewsArticle(title=f"Old{n}", slug=f"o{n}", published_at=_ago(days=10 + n)) for n in range(50)]
            + [NewsArticle(title=f"New{n}", slug=f"n{n}", published_at=_ago(hours=n + 1)) for n in range(20)]
        )

    def test_page_costs_the_same_as_the_filtered_section(self):
        self._seed()
        cutoff = _ago(days=2)
        plain = type(
            "_Plain",
            (SeoSitemap,),
            {
                "items": lambda self: NewsArticle.objects.filter(
                    published_at__gte=cutoff, published_at__lte=timezone.now()
                ).order_by("-published_at", "-pk"),
            },
        )()
        _urls(plain)  # warm: the sites app caches the Site lookup
        preferences.get("NEWS_TITLE_SOURCE")  # warm: the preferences snapshot (one read per 10 s)
        with CaptureQueriesContext(connection) as without:
            _urls(plain)
        with CaptureQueriesContext(connection) as with_news:
            urls = _urls(_sitemap())
        assert len(urls) == 20
        assert len(with_news) == len(without)

    def test_queries_do_not_grow_with_the_page(self):
        self._seed()
        _urls(_sitemap())
        with CaptureQueriesContext(connection) as small:
            _urls(_sitemap())
        NewsArticle.objects.bulk_create(
            [NewsArticle(title=f"More{n}", slug=f"m{n}", published_at=_ago(minutes=n + 1)) for n in range(200)]
        )
        with CaptureQueriesContext(connection) as large:
            assert len(_urls(_sitemap())) == 220
        assert len(large) == len(small)

    def test_every_row_query_filters_on_the_window(self):
        self._seed()
        _urls(_sitemap())
        with CaptureQueriesContext(connection) as ctx:
            _urls(_sitemap())
        table = NewsArticle._meta.db_table
        reads = [
            q["sql"] for q in ctx.captured_queries if f'FROM "{table}"' in q["sql"] or f"FROM `{table}`" in q["sql"]
        ]
        assert reads
        assert all("published_at" in sql and ">=" in sql for sql in reads)

    @pytest.mark.skipif(connection.vendor != "sqlite", reason="SQLite query plan")
    def test_window_uses_the_index(self):
        self._seed()
        plan = _sitemap()._seo_items().explain()
        assert "USING INDEX" in plan or "USING COVERING INDEX" in plan
        assert f"SCAN {NewsArticle._meta.db_table}" not in plan.replace('"', "")

    def test_index_costs_a_count_and_a_max_over_the_window(self, django_assert_num_queries):
        self._seed()
        sitemap = _sitemap()
        with django_assert_num_queries(2) as ctx:
            assert sitemap._seo_pages().num_pages == 1
        assert all("published_at" in q["sql"] and ">=" in q["sql"] for q in ctx.captured_queries)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("en", "en"),
        ("en-us", "en"),
        ("en_GB", "en"),
        ("pt-br", "pt"),
        ("sr-latn", "sr"),
        ("es-ar", "es"),
        ("ast", "ast"),
        ("zh-hans", "zh-cn"),
        ("zh-Hant", "zh-tw"),
        ("zh-cn", "zh-cn"),
        ("zh-tw", "zh-tw"),
        ("zh-hk", "zh-tw"),
        ("zh-mo", "zh-tw"),
        ("zh-sg", "zh-cn"),
        ("zh", "zh-cn"),
        ("ZH-HANT-TW", "zh-tw"),
        ("zh-hans-hk", "zh-cn"),
        ("zh-hans-tw", "zh-cn"),
        ("", None),
        ("e", None),
        ("engl", None),
        ("1x", None),
        (None, None),
        (5, None),
    ],
)
def test_google_news_language(code, expected):
    assert google_news_language(code) == expected


class TestLanguage:
    def test_default_is_language_code(self, settings):
        settings.LANGUAGE_CODE = "zh-hans"
        _article("a", _ago(hours=1))
        (url,) = _urls(_sitemap())
        assert url["news"][0].language == "zh-cn"

    def test_i18n_uses_each_url_language(self):
        _article("a", _ago(hours=1))
        sitemap = _sitemap(lambda: LanguageNewsArticle.objects.all(), i18n=True, languages=["en", "zh-hant"])
        assert [url["news"][0].language for url in _urls(sitemap)] == ["en", "zh-tw"]

    def test_alternates_skip_urls_left_out(self, settings):
        _article("a", _ago(hours=1))

        def title(self, item):
            from django.utils import translation

            return "" if translation.get_language() == "en" else item.title

        sitemap = _sitemap(
            lambda: LanguageNewsArticle.objects.all(),
            i18n=True,
            languages=["en", "th"],
            alternates=True,
            x_default=True,
            news_title=title,
        )
        (url,) = _urls(sitemap)
        assert url["location"].endswith("/th/news/a/")
        assert [alt["lang_code"] for alt in url["alternates"]] == ["th"]  # no "en", so no x-default

    def test_unusable_language_leaves_the_url_out(self, caplog):
        _article("a", _ago(hours=1))
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _urls(_sitemap(news_language=lambda self, item: "english")) == []
        assert "is not an ISO 639 code" in caplog.text


class TestRequired:
    def test_missing_name_leaves_the_url_out_with_a_warning(self, caplog):
        _article("a", _ago(hours=1))
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _urls(_sitemap(publication_name="  ")) == []
        assert "no publication name" in caplog.text

    def test_missing_date_from_a_hook(self, caplog):
        _article("a", _ago(hours=1))
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _urls(_sitemap(news_publication_date=lambda self, item: None)) == []
        assert "no publication date" in caplog.text

    def test_bad_date_from_a_hook(self, caplog):
        _article("a", _ago(hours=1))
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _urls(_sitemap(news_publication_date=lambda self, item: "yesterday")) == []
        assert "publication date is not a date" in caplog.text

    def test_title_falls_back_to_str(self):
        _article("a", _ago(hours=1), title="Fallback title")
        (url,) = _urls(_sitemap())
        assert url["news"][0].title == "Fallback title"

    def test_title_from_resolved_metadata(self):
        _article("a", _ago(hours=1), title="Model title")
        sitemap = _sitemap(seo_metadata=lambda self, item: types.SimpleNamespace(title="Resolved title"))
        (url,) = _urls(sitemap)
        assert url["news"][0].title == "Resolved title"

    def test_empty_title_leaves_the_url_out(self, caplog):
        _article("a", _ago(hours=1))
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _urls(_sitemap(news_title=lambda self, item: "  ")) == []
        assert "no title" in caplog.text

    def test_raising_hook_is_logged_and_others_listed(self, caplog):
        _article("a", _ago(hours=1))
        _article("b", _ago(hours=2))

        def title(self, item):
            if item.slug == "a":
                raise RuntimeError("boom")
            return item.title

        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _slugs(_urls(_sitemap(news_title=title))) == ["b"]
        assert "news values of sitemap item" in caplog.text and "boom" in caplog.text

    def test_xml_invalid_characters_are_removed(self):
        # PostgreSQL text columns reject NUL; the hook case below covers NUL there.
        stored = "Bad\x08 title" if connection.vendor == "postgresql" else "Bad\x00\x08 title"
        _article("a", _ago(hours=1), title=stored)
        (url,) = _urls(_sitemap())
        assert url["news"][0].title == "Bad title"

    def test_xml_invalid_characters_from_a_hook_are_removed(self):
        _article("a", _ago(hours=1))
        (url,) = _urls(_sitemap(news_title=lambda self, item: "Bad\x00\x08\x1f title"))
        assert url["news"][0].title == "Bad title"


class TestChecks:
    def _run(self, settings, cls_path):
        from seo_suite.sitemaps.checks import check_news_sitemaps

        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": {"news": cls_path}}
        return check_news_sitemaps()

    def test_complete_section_passes(self, settings):
        assert self._run(settings, "tests.test_sitemap_news.GoodNews") == []

    def test_w041_missing_values(self, settings):
        (message,) = self._run(settings, "tests.test_sitemap_news.IncompleteNews")
        assert message.id == "seo_suite.W041" and isinstance(message, checks.Warning)
        assert "publication_name or publication_date_field" in message.msg

    def test_w041_satisfied_by_the_hook(self, settings):
        assert self._run(settings, "tests.test_sitemap_news.HookNameNews") == []

    def test_w042_limits(self, settings):
        messages = self._run(settings, "tests.test_sitemap_news.WideNews")
        assert [m.id for m in messages] == ["seo_suite.W042", "seo_suite.W042"]
        assert "news_window" in messages[0].msg and "limit = 5000" in messages[1].msg

    @pytest.mark.parametrize(
        ("window", "limit"),
        [(datetime.timedelta(0), 10), (datetime.timedelta(hours=-1), 10), (2, 10), (NewsSitemap.news_window, True)],
    )
    def test_w042_bad_values(self, settings, window, limit):
        from seo_suite.sitemaps.checks import _news_limits

        cls = type("_Bad", (GoodNews,), {"news_window": window, "limit": limit})
        (message,) = _news_limits("news", cls)
        assert message.id == "seo_suite.W042"

    def test_w042_skips_a_limit_property(self):
        from seo_suite.sitemaps.checks import _news_limits

        cls = type("_Prop", (GoodNews,), {"limit": property(lambda self: 500)})
        assert _news_limits("news", cls) == []

    def test_w041_date_hook_replaces_the_field(self, settings):
        assert self._run(settings, "tests.test_sitemap_news.HookDateNews") == []

    def test_w045_never_queries(self, settings):
        executed = []

        def count(execute, sql, params, many, context):
            result = execute(sql, params, many, context)  # raises when the check blocks it
            executed.append(sql)
            return result

        with connection.execute_wrapper(count):
            assert self._run(settings, "tests.test_sitemap_news.ListNews") == []
        assert executed == []

    def test_w045_unindexed_field(self, settings):
        (message,) = self._run(settings, "tests.test_sitemap_news.UnindexedNews")
        assert message.id == "seo_suite.W045" and "has no index" in message.msg

    def test_w045_not_a_field(self, settings):
        (message,) = self._run(settings, "tests.test_sitemap_news.MissingFieldNews")
        assert message.id == "seo_suite.W045" and "is not a field" in message.msg

    def test_registered(self, settings):
        from seo_suite.checks import ALL_CHECKS
        from seo_suite.sitemaps.checks import check_news_sitemaps

        assert check_news_sitemaps in ALL_CHECKS

    def test_no_section_no_message(self):
        from seo_suite.sitemaps.checks import check_news_sitemaps

        assert check_news_sitemaps() == []


class TestBuildAndViews:
    def test_static_files_carry_news(self, tmp_path, settings):
        from seo_suite.sitemaps.build import SitemapBuilder

        _article("a", _ago(hours=1))
        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": {"news": "tests.test_sitemap_news.GoodNews"}}
        SitemapBuilder(tmp_path, "https://example.com/").run()
        root = _parse((tmp_path / "sitemap-news-1.xml").read_text())
        assert root.find("s:url/news:news/news:title", _NS).text == "Title a"

    def test_listed_in_the_main_index(self, client, settings):
        _article("a", _ago(hours=1))
        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": {"news": "tests.test_sitemap_news.GoodNews"}}
        index = client.get("/sitemap.xml")
        assert b"sitemap-news.xml" in index.content


class GoodNews(NewsSitemap):
    publication_name = "The Example Times"
    publication_date_field = "published_at"

    def items(self):
        return NewsArticle.objects.all()


class IncompleteNews(NewsSitemap):
    def items(self):
        return NewsArticle.objects.all()


class HookNameNews(GoodNews):
    publication_name = ""

    def news_publication_name(self, item):
        return "Per item"


class WideNews(GoodNews):
    news_window = datetime.timedelta(days=3)
    limit = 5000


class HookDateNews(NewsSitemap):
    publication_name = "X"

    def items(self):
        return []

    def news_publication_date(self, item):
        return None


class ListNews(GoodNews):
    def items(self):
        return list(NewsArticle.objects.all())


class UnindexedNews(NewsSitemap):
    publication_name = "X"
    publication_date_field = "published_at"

    def items(self):
        return ArticleVideo.objects.all()


class MissingFieldNews(GoodNews):
    publication_date_field = "nope"


class LanguageNewsArticle(NewsArticle):
    """A news article whose URL carries the active language."""

    class Meta:
        proxy = True
        app_label = "testapp"

    def get_absolute_url(self):
        from django.utils import translation

        return f"/{translation.get_language()}/news/{self.slug}/"
