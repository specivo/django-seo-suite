"""Video entries in sitemaps: opt-in hook, required tags, limits, signed URLs, escaping, batched prefetch."""

import datetime
import logging
import re
import types
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils.safestring import mark_safe

from seo_suite.sitemaps import SeoSitemap, SitemapVideo, UnstableVideoURL
from seo_suite.sitemaps.entries import VIDEO_NAMESPACE
from seo_suite.sitemaps.render import render_section_page, render_urlset
from seo_suite.sitemaps.videos import MAX_DESCRIPTION_LENGTH, MAX_DURATION
from tests.testapp.models import Article, ArticleVideo

pytestmark = pytest.mark.django_db

_SITE = types.SimpleNamespace(domain="example.com", name="example.com")
_NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9", "video": VIDEO_NAMESPACE[1]}
_PAGE = "https://example.com/items/a/"
_SIGNED = (
    "https://bucket.s3.amazonaws.com/v.mp4?X-Amz-Algorithm=AWS4-HMAC-SHA256"
    "&X-Amz-Credential=AKIA&X-Amz-Expires=3600&X-Amz-Signature=secretsig"
)


@pytest.fixture(autouse=True)
def _media_url(settings):
    settings.MEDIA_URL = "/media/"


class _Item:
    def __init__(self, slug):
        self.slug = slug

    def get_absolute_url(self):
        return f"/items/{self.slug}/"


def _video(**overrides):
    values = {
        "thumbnail_loc": "/thumbs/a.jpg",
        "title": "Grilling steaks",
        "description": "How to grill a steak.",
        "content_loc": "https://cdn.example.net/a.mp4",
    }
    values.update(overrides)
    return SitemapVideo(**values)


def _sitemap(items, videos=None, **attrs):
    body = {"items": lambda self: items() if callable(items) else items, "image_fields": (), **attrs}
    if videos is not None:
        body["videos"] = lambda self, item: videos(item)
    return type("_VideoSitemap", (SeoSitemap,), body)()


def _urls(sitemap):
    return sitemap.get_urls(page=1, site=_SITE, protocol="https")


def _videos(sitemap):
    return [url["videos"] for url in _urls(sitemap)]


def _render(sitemap):
    return render_section_page(sitemap, 1, _SITE, "https").content


def _parse(xml):
    return ET.fromstring(xml.encode())


def _one(videos, caplog=None):
    """The rendered ``<video:video>`` element of a one-item sitemap (``None`` when it has none)."""
    root = _parse(_render(_sitemap([_Item("a")], lambda item: videos)))
    return root.find("s:url/video:video", _NS)


def _tags(element):
    return [child.tag.split("}")[1] for child in element]


# The sitemap template before video entries existed (images only), kept to prove that a
# site defining no videos gets byte-for-byte the same file, namespaces included.
_TEMPLATE_BEFORE_VIDEOS = (Path(__file__).parent / "sitemap_template_before_videos.xml").read_text()


def _render_before_videos(urls, namespaces):
    from django.template import engines

    template = engines["django"].from_string(_TEMPLATE_BEFORE_VIDEOS)
    return template.render({"urlset": urls, "namespaces": namespaces})


class TestUnchangedWithoutVideos:
    """Installing the version with video entries changes no sitemap of a site that defines no videos."""

    def _urls(self):
        Article.objects.create(
            title="A", slug="a", updated_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        )
        sitemap = _sitemap(
            Article.objects.all,
            images=lambda self, item: ["/a.jpg"],
            i18n=True,
            languages=["en", "th"],
            alternates=True,
        )
        return _urls(sitemap)

    def test_package_views_byte_for_byte(self):
        from seo_suite.sitemaps.entries import namespaces_for

        urls = self._urls()
        assert all(url["videos"] == [] for url in urls)
        namespaces = namespaces_for(urls)
        assert ("video", VIDEO_NAMESPACE[1]) not in namespaces
        assert render_urlset(urls) == _render_before_videos(urls, namespaces)

    def test_django_views_byte_for_byte(self):
        from django.template.loader import render_to_string

        urls = self._urls()
        rendered = render_to_string("seo_suite/sitemap.xml", {"urlset": urls, "namespaces": None})
        assert "sitemap-video" not in rendered
        assert rendered == _render_before_videos(urls, None)

    def test_django_views_declare_video_once_when_used(self):
        from django.template.loader import render_to_string

        urls = _urls(
            _sitemap([_Item("a"), _Item("b"), _Item("c")], lambda item: [_video()] if item.slug != "b" else [])
        )
        rendered = render_to_string("seo_suite/sitemap.xml", {"urlset": urls, "namespaces": None})
        assert rendered.count("xmlns:video=") == 1
        assert len(_parse(rendered).findall("s:url/video:video", _NS)) == 2


class TestOptIn:
    def test_default_lists_no_video_and_reads_nothing(self):
        read = []

        class _Watched:
            def get_absolute_url(self):
                return "/x/"

            def __getattr__(self, name):
                read.append(name)
                raise AttributeError(name)

        from seo_suite.sitemaps.entries import collect_images

        item = _Watched()
        _urls(_sitemap([item], _seo_entry_collectors=(("images", collect_images),)))  # without the video step
        before = list(read)
        read.clear()
        sitemap = _sitemap([item])
        assert list(sitemap.videos(item)) == []
        assert _videos(sitemap) == [[]]
        assert read == before  # the video step looked up no attribute of the item
        xml = _render(sitemap)
        assert "sitemap-video" not in xml and "<video:" not in xml

    def test_file_without_videos_is_unchanged(self):
        sitemap = _sitemap([_Item("a"), _Item("b")])
        without_step = _sitemap([_Item("a"), _Item("b")], _seo_entry_collectors=())
        assert _render(sitemap) == _render(without_step)

    def test_namespace_only_on_pages_with_videos(self):
        xml = _render(_sitemap([_Item("a"), _Item("b")], lambda item: [_video()] if item.slug == "b" else []))
        assert xml.count(f'xmlns:video="{VIDEO_NAMESPACE[1]}"') == 1
        assert len(_parse(xml).findall("s:url/video:video", _NS)) == 1

    def test_django_views_with_the_package_template(self, rf):
        from django.contrib.sitemaps import views

        sitemaps = {"items": _sitemap([_Item("a")], lambda item: [_video()])}
        response = views.sitemap(rf.get("/sitemap.xml"), sitemaps=sitemaps, template_name="seo_suite/sitemap.xml")
        response.render()
        root = _parse(response.content.decode())
        assert root.find("s:url/video:video/video:title", _NS).text == "Grilling steaks"

    def test_plain_django_sitemap_urls_render_without_videos(self):
        xml = render_urlset([{"location": "https://example.com/x/", "alternates": []}])
        assert "sitemap-video" not in xml
        _parse(xml)


class TestTags:
    def test_required_tags_in_schema_order(self):
        element = _one([_video(player_loc="https://www.example.com/player?v=1")])
        assert _tags(element) == ["thumbnail_loc", "title", "description", "content_loc", "player_loc"]
        assert element.find("video:thumbnail_loc", _NS).text == "https://example.com/thumbs/a.jpg"
        assert element.find("video:player_loc", _NS).text == "https://www.example.com/player?v=1"

    def test_every_optional_tag(self):
        published = datetime.datetime(2026, 12, 1, 10, 30, 5, 123456, tzinfo=datetime.timezone.utc)
        element = _one(
            [
                _video(
                    duration=600,
                    publication_date=published,
                    expiration_date=datetime.date(2027, 1, 31),
                    family_friendly=False,
                    live=True,
                )
            ]
        )
        assert _tags(element) == [
            "thumbnail_loc",
            "title",
            "description",
            "content_loc",
            "duration",
            "expiration_date",
            "publication_date",
            "family_friendly",
            "live",
        ]
        assert element.find("video:duration", _NS).text == "600"
        assert element.find("video:expiration_date", _NS).text == "2027-01-31"
        written = element.find("video:publication_date", _NS).text
        assert datetime.datetime.fromisoformat(written) == published.replace(microsecond=0)
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d", written)  # W3C, with an offset
        assert element.find("video:family_friendly", _NS).text == "no"
        assert element.find("video:live", _NS).text == "yes"

    def test_family_friendly_written_only_when_false(self):
        for value in (True, None):
            assert _one([_video(family_friendly=value)]).find("video:family_friendly", _NS) is None

    def test_live_false_is_written(self):
        assert _one([_video(live=False)]).find("video:live", _NS).text == "no"

    def test_deprecated_tags_are_never_written(self):
        xml = _render(_sitemap([_Item("a")], lambda item: [_video(player_loc="https://p.example.net/1")]))
        for tag in ("category", "gallery_loc", "price", "tvshow", "allow_embed", "autoplay"):
            assert tag not in xml

    def test_naive_datetime_in_the_default_time_zone(self, settings):
        settings.TIME_ZONE = "Asia/Bangkok"
        element = _one([_video(publication_date=datetime.datetime(2026, 12, 1, 10, 0))])
        assert element.find("video:publication_date", _NS).text == "2026-12-01T10:00:00+07:00"

    @override_settings(USE_THOUSAND_SEPARATOR=True)
    def test_duration_is_never_localised(self):
        assert _one([_video(duration=MAX_DURATION)]).find("video:duration", _NS).text == "28800"

    def test_mapping_is_accepted(self):
        values = {"thumbnail_loc": "/t.jpg", "title": "T", "description": "D", "player_loc": "https://p.example/1"}
        assert _videos(_sitemap([_Item("a")], lambda item: [values]))[0][0].player_loc == "https://p.example/1"

    def test_duplicates_listed_once(self):
        videos = [_video(), _video(title="Other title"), _video(content_loc="https://cdn.example.net/b.mp4")]
        assert [v.content_loc for v in _videos(_sitemap([_Item("a")], lambda item: videos))[0]] == [
            "https://cdn.example.net/a.mp4",
            "https://cdn.example.net/b.mp4",
        ]

    def test_field_files_and_relative_urls(self):
        article = Article.objects.create(title="A", slug="a")
        row = ArticleVideo.objects.create(
            article=article, title="T", description="D", thumbnail="thumbs/a.jpg", file="videos/a.mp4"
        )
        (video,) = _videos(_sitemap([_Item("a")], lambda item: [row.sitemap_video()]))[0]
        assert video.thumbnail_loc == "https://example.com/media/thumbs/a.jpg"
        assert video.content_loc == "https://example.com/media/videos/a.mp4"
        assert video.player_loc is None


class TestRequired:
    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"title": ""}, "no title"),
            ({"title": "  \x00 "}, "no title"),
            ({"title": None}, "no title"),
            ({"description": ""}, "no description"),
            ({"description": 42}, "no description"),
            ({"thumbnail_loc": ""}, "no thumbnail_loc"),
            ({"thumbnail_loc": "data:image/png;base64,AAAA"}, "thumbnail_loc: scheme 'data'"),
            ({"content_loc": None}, "no usable content_loc or player_loc"),
            ({"content_loc": "javascript:alert(1)"}, "content_loc: scheme 'javascript'"),
        ],
    )
    def test_missing_required_value_drops_the_video_with_one_warning(self, overrides, reason, caplog):
        videos = [_video(**overrides), _video(content_loc="https://cdn.example.net/ok.mp4")]
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            urls = _urls(_sitemap([_Item("a")], lambda item: videos))
        assert [v.content_loc for v in urls[0]["videos"]] == ["https://cdn.example.net/ok.mp4"]
        assert urls[0]["location"] == _PAGE  # the URL itself stays listed
        warnings = [r.getMessage() for r in caplog.records if "video values left out" in r.getMessage()]
        assert len(warnings) == 1
        assert reason in warnings[0]

    def test_content_loc_equal_to_the_page_drops_it(self, caplog):
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _videos(_sitemap([_Item("a")], lambda item: [_video(content_loc="/items/a/")])) == [[]]
        assert "content_loc: same URL as the page" in caplog.text

    def test_player_loc_equal_to_the_page_drops_only_the_player(self, caplog):
        video = _video(player_loc=_PAGE)
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            (kept,) = _videos(_sitemap([_Item("a")], lambda item: [video]))[0]
        assert kept.content_loc == "https://cdn.example.net/a.mp4" and kept.player_loc is None
        assert "player_loc: same URL as the page" in caplog.text

    def test_player_only_is_enough(self):
        video = _video(content_loc=None, player_loc="https://www.youtube.com/embed/abc")
        assert _videos(_sitemap([_Item("a")], lambda item: [video]))[0][0].player_loc.endswith("/embed/abc")

    def test_unsupported_values(self, caplog):
        videos = [42, {"title": "T", "bogus": 1}, _video()]
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert len(_videos(_sitemap([_Item("a")], lambda item: videos))[0]) == 1
        assert "unsupported value of type int" in caplog.text
        assert "unsupported keys in a video mapping" in caplog.text


class TestLimits:
    def test_description_cut_at_2048(self):
        (video,) = _videos(_sitemap([_Item("a")], lambda item: [_video(description="x" * 5000)]))[0]
        assert len(video.description) == MAX_DESCRIPTION_LENGTH

    @pytest.mark.parametrize(
        ("duration", "written"),
        [
            (1, "1"),
            (28_800, "28800"),
            (59.6, "60"),
            (datetime.timedelta(minutes=2, seconds=5), "125"),
            (0, None),
            (-5, None),
            (28_801, None),
            (True, None),
            ("600", None),
            (float("nan"), None),
        ],
    )
    def test_duration_bounds(self, duration, written, caplog):
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            element = _one([_video(duration=duration)])
        assert element is not None  # a bad optional value never drops the video
        tag = element.find("video:duration", _NS)
        assert (tag.text if tag is not None else None) == written
        assert ("duration" in caplog.text) == (written is None)

    @pytest.mark.parametrize("field", ["publication_date", "expiration_date"])
    def test_bad_date_leaves_the_tag_out(self, field, caplog):
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            element = _one([_video(**{field: "1st of December"})])
        assert element.find(f"video:{field}", _NS) is None
        assert f"{field} is not a date" in caplog.text

    def test_bad_flag_leaves_the_tag_out(self, caplog):
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            element = _one([_video(family_friendly="no", live="yes")])
        assert element.find("video:family_friendly", _NS) is None
        assert element.find("video:live", _NS) is None
        assert "family_friendly is not a bool" in caplog.text


class TestSignedUrls:
    @pytest.mark.parametrize("field", ["thumbnail_loc", "content_loc"])
    def test_dropped_in_production(self, field, caplog):
        video = _video(**{field: _SIGNED, "player_loc": "https://p.example.net/1"})
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            videos = _videos(_sitemap([_Item("a")], lambda item: [video]))[0]
        if field == "thumbnail_loc":
            assert videos == []
        else:
            assert videos[0].content_loc is None and videos[0].player_loc == "https://p.example.net/1"
        assert "signed, expiring URL" in caplog.text
        assert "secretsig" not in caplog.text and "AKIA" not in caplog.text

    @override_settings(DEBUG=True)
    def test_raises_under_debug(self):
        with pytest.raises(UnstableVideoURL) as excinfo:
            _urls(_sitemap([_Item("a")], lambda item: [_video(content_loc=_SIGNED)]))
        assert "secretsig" not in str(excinfo.value)
        assert "bucket.s3.amazonaws.com/v.mp4" in str(excinfo.value)

    def test_image_hook_override_covers_videos(self):
        sitemap = _sitemap(
            [_Item("a")],
            lambda item: [_video(content_loc="https://cdn.example.net/a.mp4?token=1")],
            is_stable_image_url=lambda self, url: "token=" not in url,
        )
        assert _videos(sitemap) == [[]]

    def test_video_hook_overrides_detection(self):
        sitemap = _sitemap(
            [_Item("a")],
            lambda item: [_video(content_loc=_SIGNED)],
            is_stable_video_url=lambda self, url: True,
        )
        assert _videos(sitemap)[0][0].content_loc == _SIGNED


class TestEscaping:
    def test_hostile_text_stays_escaped(self):
        title = mark_safe('</video:title><video:price>0</video:price><b a="1">&amp;')
        description = 'Tom & Jerry\'s <script>alert(1)</script> "quoted" ]]> \x01\x0b￾ end'
        xml = _render(_sitemap([_Item("a")], lambda item: [_video(title=title, description=description)]))
        assert "<script>" not in xml and "<video:price>" not in xml and "<b " not in xml
        element = _parse(xml).find("s:url/video:video", _NS)  # parses: no XML-invalid character left
        assert element.find("video:title", _NS).text == str(title)
        assert element.find("video:description", _NS).text == (
            'Tom & Jerry\'s <script>alert(1)</script> "quoted" ]]>  end'
        )

    def test_hostile_urls_stay_inside_their_tags(self):
        video = _video(
            thumbnail_loc='/t.jpg?a=1&b="><x/>',
            content_loc="https://cdn.example.net/a.mp4?q=<tag>&r='",
            player_loc="https://p.example.net/embed?id=1]]><y/>",
        )
        xml = _render(_sitemap([_Item("a")], lambda item: [video]))
        assert "<x/>" not in xml and "<tag>" not in xml and "<y/>" not in xml
        element = _parse(xml).find("s:url/video:video", _NS)
        assert element.find("video:thumbnail_loc", _NS).text == "https://example.com/t.jpg?a=1&b=%22%3E%3Cx/%3E"
        assert element.find("video:content_loc", _NS).text == "https://cdn.example.net/a.mp4?q=%3Ctag%3E&r='"

    def test_credentials_in_a_player_url_are_dropped(self, caplog):
        video = _video(content_loc=None, player_loc="https://user:secret@p.example.net/1")
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _videos(_sitemap([_Item("a")], lambda item: [video])) == [[]]
        assert "credentials in URL" in caplog.text and "secret" not in caplog.text


class TestFailures:
    def test_raising_videos_is_logged_and_item_listed(self, caplog):
        def videos(item):
            if item.slug == "bad":
                raise RuntimeError("video service down")
            return [_video()]

        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            urls = _urls(_sitemap([_Item("bad"), _Item("good")], videos))
        assert [len(url["videos"]) for url in urls] == [0, 1]
        assert "listed without videos" in caplog.text

    def test_raising_generator_midway_lists_no_videos(self):
        def videos(item):
            yield _video()
            raise RuntimeError("broken")

        assert _videos(_sitemap([_Item("a")], videos)) == [[]]

    def test_videos_and_images_are_independent(self):
        def videos(item):
            raise RuntimeError("broken")

        sitemap = _sitemap([_Item("a")], videos, images=lambda self, item: ["/a.jpg"])
        (url,) = _urls(sitemap)
        assert url["videos"] == [] and [image.loc for image in url["images"]] == ["https://example.com/a.jpg"]


class TestQueries:
    def _seed(self, count=30, videos=2, start=0):
        articles = Article.objects.bulk_create(
            [Article(title=f"A{i}", slug=f"a{i}") for i in range(start, start + count)]
        )
        ArticleVideo.objects.bulk_create(
            [
                ArticleVideo(
                    article=article,
                    title=f"{article.slug} video {n}",
                    description="A video.",
                    thumbnail=f"thumbs/{article.slug}-{n}.jpg",
                    file=f"videos/{article.slug}-{n}.mp4",
                    duration=60,
                )
                for article in Article.objects.filter(slug__in=[a.slug for a in articles])
                for n in range(videos)
            ]
        )

    @staticmethod
    def _video_sitemap(**attrs):
        return _sitemap(
            Article.objects.all,
            lambda item: [row.sitemap_video() for row in item.videos.all()],
            entry_prefetch_related=("videos",),
            **attrs,
        )

    @staticmethod
    def _count(sitemap):
        _urls(_sitemap(Article.objects.all))  # warm: the sites app caches the Site lookup
        with CaptureQueriesContext(connection) as ctx:
            urls = _urls(sitemap)
        return urls, len(ctx.captured_queries)

    def test_videos_cost_one_query_per_page(self, django_assert_num_queries):
        self._seed()
        _plain, without = self._count(_sitemap(Article.objects.all))
        with django_assert_num_queries(without + 1):
            urls = _urls(self._video_sitemap())
        assert [len(url["videos"]) for url in urls] == [2] * 30

    def test_queries_do_not_grow_with_the_page(self):
        self._seed(count=10)
        _small_urls, small = self._count(self._video_sitemap())
        self._seed(count=90, start=10)
        urls, large = self._count(self._video_sitemap())
        assert len(urls) == 100
        assert large == small

    def test_default_adds_no_query(self, django_assert_num_queries):
        self._seed()
        _plain, without = self._count(_sitemap(Article.objects.all, _seo_entry_collectors=()))
        with django_assert_num_queries(without):
            _urls(_sitemap(Article.objects.all))

    def test_later_keyset_page(self, django_assert_num_queries):
        self._seed(count=25)
        sitemap = self._video_sitemap(limit=10)
        pages = sitemap._seo_pages()
        self._count(sitemap)  # warm
        without = CaptureQueriesContext(connection)
        with without:
            _sitemap(Article.objects.all, limit=10)._seo_get_urls(3, _SITE, "https", bounds=pages.bounds)
        with django_assert_num_queries(len(without) + 1):
            urls = self._video_sitemap(limit=10)._seo_get_urls(3, _SITE, "https", bounds=pages.bounds)
        assert [len(url["videos"]) for url in urls] == [2] * 5
        assert urls[0]["videos"][0].thumbnail_loc == "https://example.com/media/thumbs/a20-0.jpg"

    def test_images_and_videos_share_one_prefetch_call(self):
        self._seed(count=3)
        calls = []

        def prefetch(self, items):
            calls.append(len(items))

        sitemap = _sitemap(
            Article.objects.all,
            lambda item: [],
            images=lambda self, item: [],
            prefetch_entries=prefetch,
        )
        _urls(sitemap)
        assert calls == [3]


class TestI18n:
    def test_videos_per_language_url(self):
        from django.utils import translation

        class _Lang(_Item):
            def get_absolute_url(self):
                return f"/{translation.get_language()}/x/"

        sitemap = _sitemap(
            [_Lang("a")],
            lambda item: [_video(title=f"Title {translation.get_language()}")],
            i18n=True,
            languages=["en", "th"],
        )
        assert [[v.title for v in videos] for videos in _videos(sitemap)] == [["Title en"], ["Title th"]]


class TestBuild:
    def test_static_files_carry_videos(self, tmp_path, settings):
        from seo_suite.sitemaps.build import SitemapBuilder

        article = Article.objects.create(title="A", slug="a")
        ArticleVideo.objects.create(
            article=article, title="T", description="D", thumbnail="thumbs/a.jpg", player_url="https://p.example.net/1"
        )
        settings.SEO_SUITE = {
            **getattr(settings, "SEO_SUITE", {}),
            "SITEMAPS": {"articles": "tests.test_sitemap_videos.ArticleVideoSitemap"},
        }
        SitemapBuilder(tmp_path, "https://example.com/").run()
        root = _parse((tmp_path / "sitemap-articles-1.xml").read_text())
        assert root.find("s:url/video:video/video:player_loc", _NS).text == "https://p.example.net/1"


class ArticleVideoSitemap(SeoSitemap):
    entry_prefetch_related = ("videos",)

    def items(self):
        return Article.objects.all()

    def videos(self, item):
        return [row.sitemap_video() for row in item.videos.all()]


class TestSecurityReview:
    """Regressions found by the security review of video entries."""

    @pytest.mark.parametrize(
        ("timezone_name", "field", "value"),
        [
            ("Europe/Berlin", "expiration_date", datetime.datetime.max.replace(tzinfo=datetime.timezone.utc)),
            ("America/New_York", "publication_date", datetime.datetime(1, 1, 1, tzinfo=datetime.timezone.utc)),
            ("Asia/Bangkok", "expiration_date", datetime.datetime.max),
        ],
    )
    def test_extreme_datetimes_never_fail_the_page(self, settings, timezone_name, field, value):
        settings.TIME_ZONE = timezone_name
        element = _one([_video(**{field: value})])
        assert element is not None
        tag = element.find(f"video:{field}", _NS)
        assert tag.text.startswith(("9999-12-31T23:59:59", "0001-01-01T00:00:00"))
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d", tag.text)

    @pytest.mark.parametrize("duration", [float("inf"), float("-inf"), 10**30])
    def test_infinite_or_huge_duration_keeps_the_video(self, duration):
        element = _one([_video(duration=duration)])
        assert element is not None and element.find("video:duration", _NS) is None

    def test_videos_per_url_are_capped(self, caplog):
        from seo_suite.sitemaps.videos import MAX_VIDEOS_PER_URL

        read = []

        def endless(item):
            n = 0
            while True:
                read.append(n)
                yield _video(content_loc=f"https://cdn.example.net/{n}.mp4")
                n += 1

        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            (videos,) = _videos(_sitemap([_Item("a")], endless))
        assert len(videos) == MAX_VIDEOS_PER_URL
        assert len(read) == MAX_VIDEOS_PER_URL + 1
        assert f"more than {MAX_VIDEOS_PER_URL} videos" in caplog.text

    def test_lazy_translations_are_text(self):
        from django.utils.translation import gettext_lazy

        (video,) = _videos(_sitemap([_Item("a")], lambda item: [_video(title=gettext_lazy("Hello"))]))[0]
        assert video.title == "Hello"

    @pytest.mark.parametrize(
        "url",
        [
            "https://stream.mux.com/x.m3u8?token=eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjF9.c2ln",
            "https://players.example.net/v.mp4?bcov_auth=eyJhbGciOiJSUzI1NiJ9.eyJleHAiOjF9.c2ln",
            "https://cdn.jwplayer.com/v2/media/x?exp=1&sig=abc",
            "https://cdn.example.net/v.mp4?signature=abc&e=1",
            "https://cdnapisec.kaltura.com/p/1/playManifest?ks=djJ8MTIz",
        ],
    )
    def test_video_platform_signatures_are_detected(self, url):
        from seo_suite.sitemaps import is_signed_url

        assert is_signed_url(url)
        assert _videos(_sitemap([_Item("a")], lambda item: [_video(content_loc=url)])) == [[]]

    def test_plain_tokens_are_not_signatures(self):
        from seo_suite.sitemaps import is_signed_url

        assert not is_signed_url("https://cdn.example.net/v.mp4?token=abc")
        assert not is_signed_url("https://cdn.example.net/v.mp4?auth=yes")

    @pytest.mark.parametrize(
        ("value", "written"),
        [
            ("https://good.com\\.evil.com/v.mp4", None),
            ("https://evil\u3002com/v.mp4", "https://evil.com/v.mp4"),
            ("https://b\u00fccher.example/v.mp4", "https://xn--bcher-kva.example/v.mp4"),
            ("https://a.com\u00a0/v.mp4", None),
            ("https://a.com:0/v.mp4", None),
        ],
    )
    def test_hosts_are_written_as_crawlers_resolve_them(self, value, written):
        videos = _videos(_sitemap([_Item("a")], lambda item: [_video(content_loc=value)]))[0]
        assert [v.content_loc for v in videos] == ([written] if written else [])

    @override_settings(DEBUG=True)
    def test_debug_message_shows_only_host_and_first_segment(self):
        url = "https://videodelivery.example.net/abc/eyJsecret/manifest/video.m3u8?Expires=1&Signature=s"
        with pytest.raises(UnstableVideoURL) as excinfo:
            _urls(_sitemap([_Item("a")], lambda item: [_video(content_loc=url)]))
        assert "videodelivery.example.net/abc" in str(excinfo.value)
        assert "eyJsecret" not in str(excinfo.value)


class TestCodeReview:
    """Regressions found by the code review of video entries."""

    def test_offsets_with_seconds_become_utc(self):
        from zoneinfo import ZoneInfo

        value = datetime.datetime(1800, 1, 1, tzinfo=ZoneInfo("Europe/Paris"))  # local mean time +00:09:21
        written = _one([_video(publication_date=value)]).find("video:publication_date", _NS).text
        assert written == "1799-12-31T23:50:39+00:00"

    def test_cleaning_is_idempotent(self):
        published = datetime.datetime(2026, 12, 1, 10, 0, tzinfo=datetime.timezone.utc)
        values = [_video(publication_date=published, duration=60)]
        (first,) = _videos(_sitemap([_Item("a")], lambda item: values))[0]
        (again,) = _videos(_sitemap([_Item("a")], lambda item: [first]))[0]
        assert again == first
        assert first.publication_date == "2026-12-01T10:00:00+00:00" and first.duration == 60

    def test_iso_strings_are_accepted(self):
        value = _video(publication_date="2026-12-01", expiration_date="2027-01-01T00:00:00+07:00")
        (video,) = _videos(_sitemap([_Item("a")], lambda item: [value]))[0]
        assert video.publication_date == "2026-12-01"
        assert video.expiration_date == "2027-01-01T00:00:00+07:00"

    def test_subclass_output_is_plain(self):
        from dataclasses import asdict, dataclass

        @dataclass(frozen=True, kw_only=True)
        class Strict(SitemapVideo):
            def __post_init__(self):
                if not isinstance(self.publication_date, datetime.date):
                    raise TypeError("publication_date must be a date")

        value = Strict(**{**asdict(_video()), "publication_date": datetime.date(2026, 1, 1)})
        (video,) = _videos(_sitemap([_Item("a")], lambda item: [value]))[0]
        assert type(video) is SitemapVideo and video.publication_date == "2026-01-01"

    def test_decimal_duration(self):
        from decimal import Decimal

        assert _one([_video(duration=Decimal("90.4"))]).find("video:duration", _NS).text == "90"

    def test_cap_counts_listed_videos_not_bad_values(self):
        values = [_video(title="")] * 1500 + [_video()]
        assert len(_videos(_sitemap([_Item("a")], lambda item: values))[0]) == 1

    def test_reading_stops_after_ten_thousand_values(self, caplog):
        read = []

        def endless(item):
            while True:
                read.append(1)
                yield _video(title="")

        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _videos(_sitemap([_Item("a")], endless)) == [[]]
        assert len(read) == 10_000
        assert "stopped reading after 10000 values" in caplog.text

    def test_page_url_comparison_with_a_non_ascii_path(self, caplog):
        class _Thai(_Item):
            def get_absolute_url(self):
                return "/items/ไทย/"

        video = _video(content_loc="/items/ไทย/")
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _videos(_sitemap([_Thai("a")], lambda item: [video])) == [[]]
        assert "content_loc: same URL as the page" in caplog.text

    def test_django_views_mixing_plain_and_video_sections(self, rf):
        from django.contrib.sitemaps import Sitemap, views

        class _Plain(Sitemap):
            def items(self):
                return ["/plain/"]

            def location(self, item):
                return item

        sitemaps = {"plain": _Plain, "videos": _sitemap([_Item("a")], lambda item: [_video()])}
        response = views.sitemap(rf.get("/sitemap.xml"), sitemaps=sitemaps, template_name="seo_suite/sitemap.xml")
        response.render()
        content = response.content.decode()
        assert content.count("xmlns:video=") == 1
        assert len(_parse(content).findall("s:url", _NS)) == 2

    @pytest.mark.parametrize("host", ["straße.de", "σος.gr", "a‍b.example"])
    def test_ambiguous_international_hosts_are_dropped(self, host, caplog):
        video = _video(content_loc=f"https://{host}/v.mp4")
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _videos(_sitemap([_Item("a")], lambda item: [video])) == [[]]
        assert "ambiguous international host" in caplog.text

    @pytest.mark.parametrize(
        "url",
        ["https://www.example.net/v.mp4?access_token=ya29.opaque", "https://www.example.net/v.mp4?jwt=abc"],
    )
    def test_access_tokens_are_signatures_by_name(self, url):
        from seo_suite.sitemaps import is_signed_url

        assert is_signed_url(url)
