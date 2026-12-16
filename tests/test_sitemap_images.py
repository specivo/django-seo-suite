"""Image entries in sitemaps: hooks, URL cleaning, signed URLs, limits, escaping, batched prefetch."""

import logging
import types
import xml.etree.ElementTree as ET

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from seo_suite.metadata import SeoMetadata
from seo_suite.resolver import Resolver
from seo_suite.sitemaps import SeoSitemap, SitemapImage, UnstableImageURL
from seo_suite.sitemaps.entries import IMAGE_NAMESPACE, MAX_IMAGES_PER_URL, entry_url, is_signed_url
from seo_suite.sitemaps.render import render_section_page, render_urlset
from tests.testapp.models import Article, ArticlePhoto, Gallery

pytestmark = pytest.mark.django_db

_SITE = types.SimpleNamespace(domain="example.com", name="example.com")


@pytest.fixture(autouse=True)
def _media_url(settings):
    settings.MEDIA_URL = "/media/"


_NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9", "image": IMAGE_NAMESPACE[1]}


class _Item:
    """A non-model item with a path and fixed images."""

    def __init__(self, slug, images=()):
        self.slug = slug
        self.pictures = list(images)

    def get_absolute_url(self):
        return f"/items/{self.slug}/"


def _sitemap(items, images=None, **attrs):
    body = {"items": lambda self: items() if callable(items) else items, **attrs}
    if images is not None:
        body["images"] = lambda self, item: images(item)
    return type("_ImageSitemap", (SeoSitemap,), body)()


def _urls(sitemap):
    return sitemap.get_urls(page=1, site=_SITE, protocol="https")


def _image_locs(sitemap):
    return [[image.loc for image in url["images"]] for url in _urls(sitemap)]


def _render(sitemap):
    return render_section_page(sitemap, 1, _SITE, "https").content


def _parse(xml):
    return ET.fromstring(xml.encode())


class TestNamespace:
    def test_declared_only_on_pages_with_images(self):
        without = _render(_sitemap([_Item("a")], lambda item: []))
        assert "sitemap-image" not in without
        assert "<image:" not in without
        with_images = _render(_sitemap([_Item("a"), _Item("b")], lambda item: ["/a.jpg"] if item.slug == "b" else []))
        assert f'xmlns:image="{IMAGE_NAMESPACE[1]}"' in with_images
        root = _parse(with_images)
        locs = [el.text for el in root.iterfind("s:url/image:image/image:loc", _NS)]
        assert locs == ["https://example.com/a.jpg"]

    def test_only_loc_is_written(self):
        xml = _render(_sitemap([_Item("a")], lambda item: [SitemapImage("https://cdn.example.net/a.jpg")]))
        assert "<image:image><image:loc>https://cdn.example.net/a.jpg</image:loc></image:image>" in xml
        for deprecated in ("caption", "title", "geo_location", "license"):
            assert f"image:{deprecated}" not in xml

    def test_django_views_with_the_package_template(self, rf):
        from django.contrib.sitemaps import views

        sitemaps = {"items": _sitemap([_Item("a")], lambda item: ["/a.jpg"])}
        response = views.sitemap(rf.get("/sitemap.xml"), sitemaps=sitemaps, template_name="seo_suite/sitemap.xml")
        response.render()
        root = _parse(response.content.decode())
        assert root.find("s:url/image:image/image:loc", _NS).text.endswith("/a.jpg")

    def test_plain_django_sitemap_urls_render_without_images(self):
        xml = render_urlset([{"location": "https://example.com/x/", "alternates": []}])
        assert "sitemap-image" not in xml
        _parse(xml)


class TestUrls:
    def test_relative_protocol_relative_and_cdn(self):
        values = [
            "/media/a.jpg",
            "//cdn.example.net/b.jpg",
            "https://cdn.example.net/c.jpg",
            "http://old.example/d.png",
        ]
        assert _image_locs(_sitemap([_Item("a")], lambda item: values)) == [
            [
                "https://example.com/media/a.jpg",
                "https://cdn.example.net/b.jpg",
                "https://cdn.example.net/c.jpg",
                "http://old.example/d.png",
            ]
        ]

    def test_follows_the_sitemap_protocol(self):
        urls = _sitemap([_Item("a")], lambda item: ["/a.jpg"]).get_urls(site=_SITE, protocol="http")
        assert urls[0]["images"] == [SitemapImage("http://example.com/a.jpg")]

    @pytest.mark.parametrize(
        "value",
        [
            "data:image/png;base64,iVBORw0KGgo=",
            "DATA:image/png;base64,AAAA",
            "javascript:alert(1)",
            "ftp://example.com/a.jpg",
            "images/a.jpg",
            "https:///a.jpg",
            "https://example.com/" + "a" * 2100 + ".jpg",
        ],
    )
    def test_unusable_values_dropped_with_one_warning(self, value, caplog):
        sitemap = _sitemap([_Item("a")], lambda item: [value, value, "/ok.jpg"])
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _image_locs(sitemap) == [["https://example.com/ok.jpg"]]
        warnings = [r for r in caplog.records if "images left out" in r.getMessage()]
        assert len(warnings) == 1
        assert "(2)" in warnings[0].getMessage()

    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            ("http://[::1/a.jpg", "malformed URL"),
            ("https://example.com:99999/a.jpg", "malformed URL"),
            ("/a\ud800.jpg", "malformed URL"),
            ("https://exa mple.com/a.jpg", "malformed host"),
            ("https://user:secret@example.com/a.jpg", "credentials in URL"),
            ("\x00https://example.com/a.jpg", "control characters"),
            ("https://example.com/a\x85.jpg", "control characters"),
        ],
    )
    def test_malformed_value_drops_only_itself(self, value, reason, caplog):
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _image_locs(_sitemap([_Item("a")], lambda item: [value, "/ok.jpg"])) == [
                ["https://example.com/ok.jpg"]
            ]
        assert reason in caplog.text
        assert "secret" not in caplog.text

    def test_fragment_removed(self):
        values = ["/a.jpg#top", "/a.jpg", "https://cdn.example.net/b.jpg#x"]
        assert _image_locs(_sitemap([_Item("a")], lambda item: values)) == [
            ["https://example.com/a.jpg", "https://cdn.example.net/b.jpg"]
        ]

    def test_empty_field_file_from_images_is_skipped(self):
        gallery = Gallery.objects.create(slug="g", cover="")
        sitemap = _sitemap([_Item("a")], lambda item: [gallery.cover, "/ok.jpg"])
        assert _image_locs(sitemap) == [["https://example.com/ok.jpg"]]

    def test_duplicates_listed_once(self):
        values = ["/a.jpg", "https://example.com/a.jpg", SitemapImage("/a.jpg")]
        assert _image_locs(_sitemap([_Item("a")], lambda item: values)) == [["https://example.com/a.jpg"]]

    def test_non_ascii_and_spaces_encoded(self):
        locs = _image_locs(_sitemap([_Item("a")], lambda item: ["/фото/a b.jpg"]))
        assert locs == [["https://example.com/%D1%84%D0%BE%D1%82%D0%BE/a%20b.jpg"]]

    def test_unsupported_type_dropped(self, caplog):
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _image_locs(_sitemap([_Item("a")], lambda item: [42, "/a.jpg"])) == [["https://example.com/a.jpg"]]
        assert "unsupported value of type int" in caplog.text

    def test_entry_url_helper(self):
        assert entry_url("", "https", "example.com") is None
        assert entry_url(None, "https", "example.com") is None
        assert entry_url("  /a.jpg ", "https", "example.com") == "https://example.com/a.jpg"


class TestLimit:
    def test_1001_images_become_1000_with_one_warning(self, caplog):
        values = [f"/img/{i}.jpg" for i in range(MAX_IMAGES_PER_URL + 1)]
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            urls = _urls(_sitemap([_Item("a"), _Item("b")], lambda item: values))
        assert [len(url["images"]) for url in urls] == [1000, 1000]
        assert urls[0]["images"][-1].loc == "https://example.com/img/999.jpg"
        warnings = [r for r in caplog.records if "more than 1000 images" in r.getMessage()]
        assert len(warnings) == 2  # one per item

    def test_exactly_1000_no_warning(self, caplog):
        values = [f"/img/{i}.jpg" for i in range(MAX_IMAGES_PER_URL)]
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert len(_urls(_sitemap([_Item("a")], lambda item: values))[0]["images"]) == 1000
        assert "images left out" not in caplog.text

    def test_generator_is_not_read_past_the_limit(self):
        read = []

        def endless(item):
            i = 0
            while True:
                read.append(i)
                yield f"/img/{i}.jpg"
                i += 1

        assert len(_urls(_sitemap([_Item("a")], endless))[0]["images"]) == 1000
        assert len(read) == 1001


#: A signature value that cannot appear in a logged memory address (not hexadecimal).
SIG = "zqSIGwx"

SIGNED = {
    "s3 sigv4": "https://bucket.s3.amazonaws.com/a.jpg?X-Amz-Algorithm=AWS4-HMAC-SHA256"
    f"&X-Amz-Credential=AKIA%2F20261215&X-Amz-Date=20261215T000000Z&X-Amz-Expires=3600&X-Amz-Signature={SIG}",
    "s3 credential only": "https://bucket.s3.amazonaws.com/a.jpg?x-amz-credential=AKIA",
    "s3 sigv2": f"https://bucket.s3.amazonaws.com/a.jpg?AWSAccessKeyId=AKIA&Expires=1&Signature={SIG}",
    "gcs v4": f"https://storage.googleapis.com/b/a.jpg?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Signature={SIG}",
    "gcs v2": f"https://storage.googleapis.com/b/a.jpg?GoogleAccessId=x%40y&Expires=1&Signature={SIG}",
    "cloudfront canned": f"https://d1.cloudfront.net/a.jpg?Expires=1&Signature={SIG}&Key-Pair-Id=K1",
    "cloudfront custom": f"https://d1.cloudfront.net/a.jpg?Policy=eyJ9&Signature={SIG}&Key-Pair-Id=K1",
    "azure sas": f"https://acct.blob.core.windows.net/c/a.jpg?sv=2022-11-02&se=2026-12-16T00%3A00Z&sr=b&sp=r&sig={SIG}",
    "azure stored policy": f"https://acct.blob.core.windows.net/c/a.jpg?si=policy1&sig={SIG}",
    "s3 expires only": "https://bucket.s3.amazonaws.com/a.jpg?X-Amz-Date=20261215T000000Z&X-Amz-Expires=3600",
    "s3 encoded name": f"https://bucket.s3.amazonaws.com/a.jpg?X%2DAmz%2DSignature={SIG}",
    "alibaba oss": f"https://b.oss-cn-hangzhou.aliyuncs.com/a.jpg?OSSAccessKeyId=k&Expires=1&Signature={SIG}",
    "backblaze b2": f"https://f000.backblazeb2.com/file/b/a.jpg?Authorization={SIG}",
    "akamai": f"https://cdn.example.net/a.jpg?hdnts=exp%3D1~acl%3D%2F*~hmac%3D{SIG}",
    "akamai token": f"https://cdn.example.net/a.jpg?__token__=exp%3D1~hmac%3D{SIG}",
    "tencent cos": f"https://b.cos.ap-beijing.myqcloud.com/a.jpg?q-sign-algorithm=sha1&q-signature={SIG}",
    "edge token": f"https://cdn.example.net/a.jpg?token={SIG}&expires=1",
    "firebase": f"https://firebasestorage.googleapis.com/v0/b/x/o/a.jpg?alt=media&token={SIG}",
}


class TestSignedUrls:
    @pytest.mark.parametrize("url", SIGNED.values(), ids=SIGNED.keys())
    def test_detected(self, url):
        assert is_signed_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.net/a.jpg",
            "https://cdn.example.net/a.jpg?v=3",
            "https://cdn.example.net/a.jpg?signature=1",  # a signature alone, no expiry
            "https://cdn.example.net/a.jpg?se=1",
            "https://cdn.example.net/a.jpg?Expires=1",
            "https://cdn.example.net/a.jpg?w=200&s=1",  # imgix-style stable signature
            "https://cdn.example.net/a.jpg?token=abc",  # a token alone, no expiry
            "https://cdn.example.net/a.jpg?sig=1",
            "https://cdn.example.net/a.jpg#X-Amz-Signature=abc",
        ],
    )
    def test_not_detected(self, url):
        assert not is_signed_url(url)

    @pytest.mark.parametrize("url", SIGNED.values(), ids=SIGNED.keys())
    def test_dropped_in_production(self, url, caplog):
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            locs = _image_locs(_sitemap([_Item("a")], lambda item: [url, "/ok.jpg"]))
        assert locs == [["https://example.com/ok.jpg"]]
        assert "signed, expiring URL" in caplog.text
        assert SIG not in caplog.text  # the signature is never logged (not hex: the item's repr holds an address)

    @override_settings(DEBUG=True)
    def test_raises_under_debug(self):
        sitemap = _sitemap([_Item("a")], lambda item: [SIGNED["s3 sigv4"]])
        with pytest.raises(UnstableImageURL) as excinfo:
            _urls(sitemap)
        assert "X-Amz-Signature" not in str(excinfo.value)
        assert "bucket.s3.amazonaws.com/a.jpg" in str(excinfo.value)

    @override_settings(DEBUG=True)
    def test_debug_message_hides_tokens_in_the_path(self):
        url = "https://cdn.example.net/secret-token-xyz/" + "p" * 100 + f".jpg?Expires=1&Signature={SIG}"
        with pytest.raises(UnstableImageURL) as excinfo:
            _urls(_sitemap([_Item("a")], lambda item: [url]))
        assert SIG not in str(excinfo.value)
        assert ".jpg" not in str(excinfo.value)  # the path is cut at 80 characters

    @override_settings(DEBUG=True)
    def test_limit_is_checked_before_the_signature(self):
        values = [f"/img/{i}.jpg" for i in range(MAX_IMAGES_PER_URL)] + [SIGNED["s3 sigv4"]]
        assert len(_urls(_sitemap([_Item("a")], lambda item: values))[0]["images"]) == 1000

    def test_hook_overrides_detection(self):
        sitemap = _sitemap(
            [_Item("a")],
            lambda item: ["https://cdn.example.net/a.jpg?token=1", "https://cdn.example.net/b.jpg"],
            is_stable_image_url=lambda self, url: "token=" not in url,
        )
        assert _image_locs(sitemap) == [["https://cdn.example.net/b.jpg"]]


class TestFailures:
    def test_raising_images_is_logged_and_item_listed(self, caplog):
        def images(item):
            if item.slug == "bad":
                raise RuntimeError("storage down")
            return ["/a.jpg"]

        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            urls = _urls(_sitemap([_Item("bad"), _Item("good")], images))
        assert [url["location"] for url in urls] == [
            "https://example.com/items/bad/",
            "https://example.com/items/good/",
        ]
        assert [len(url["images"]) for url in urls] == [0, 1]
        assert "listed without images" in caplog.text

    def test_raising_generator_midway_lists_no_images(self):
        def images(item):
            yield "/a.jpg"
            raise RuntimeError("broken")

        assert _image_locs(_sitemap([_Item("a")], images)) == [[]]

    def test_failing_prefetch_is_logged_and_page_renders(self, caplog):
        def prefetch(self, items):
            raise RuntimeError("prefetch broken")

        sitemap = _sitemap([_Item("a")], lambda item: ["/a.jpg"], prefetch_entries=prefetch)
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            assert _image_locs(sitemap) == [["https://example.com/a.jpg"]]
        assert "prefetch_entries() of sitemap" in caplog.text


class TestDefaultImageFields:
    def test_cover_file_listed_and_empty_file_skipped(self):
        Gallery.objects.create(slug="with", cover="covers/a.jpg")
        Gallery.objects.create(slug="without", cover="")
        sitemap = _sitemap(lambda: Gallery.objects.order_by("pk"), image_fields=("cover",))
        assert _image_locs(sitemap) == [["https://example.com/media/covers/a.jpg"], []]

    def test_no_image_fields_by_default(self):
        # Images are opt-in: a ``cover`` field is not listed until image_fields names it.
        Gallery.objects.create(slug="with", cover="covers/a.jpg")
        assert SeoSitemap.image_fields == ()
        assert _image_locs(_sitemap(lambda: Gallery.objects.all())) == [[]]

    def test_missing_attribute_is_ignored(self):
        Article.objects.create(title="A", slug="a")
        assert _image_locs(_sitemap(Article.objects.all)) == [[]]

    def test_relation_field_is_skipped_without_a_query(self, caplog, django_assert_num_queries):
        from tests.testapp.models import Author, Post

        author = Author.objects.create(name="A")
        Post.objects.create(title="P", slug="p", author=author)
        sitemap = _sitemap(lambda: Post.objects.all(), image_fields=("author",))
        _urls(_sitemap(lambda: Post.objects.all(), image_fields=()))  # warm the site lookup
        baseline = CaptureQueriesContext(connection)
        with baseline:
            _urls(_sitemap(lambda: Post.objects.all(), image_fields=()))
        with caplog.at_level(logging.WARNING, logger="seo_suite"), django_assert_num_queries(len(baseline)):
            assert _image_locs(sitemap) == [[]]
        assert "images left out" not in caplog.text

    def test_other_value_types_are_skipped_silently(self, caplog):
        item = types.SimpleNamespace(get_absolute_url=lambda: "/x/", cover=object(), hero=42)
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert _image_locs(_sitemap([item], image_fields=("cover", "hero"))) == [[]]
        assert "images left out" not in caplog.text

    def test_string_and_several_fields(self):
        item = types.SimpleNamespace(get_absolute_url=lambda: "/x/", hero="/h.jpg", thumb="", cover=None)
        assert _image_locs(_sitemap([item], image_fields="hero")) == [["https://example.com/h.jpg"]]
        assert _image_locs(_sitemap([item], image_fields=("thumb", "hero", "cover"))) == [["https://example.com/h.jpg"]]
        assert _image_locs(_sitemap([item], image_fields=())) == [[]]


class TestEscaping:
    HOSTILE = [
        '/a.jpg?x=1&y=2"><script>alert(1)</script>',
        "https://cdn.example.net/b.jpg?q=<tag>&amp;'",
        "/c.jpg?\x00\x1f\x7f",
        "/d.jpg]]><x/>",
    ]

    def test_hostile_urls_stay_inside_image_loc(self):
        xml = _render(_sitemap([_Item("a")], lambda item: self.HOSTILE))
        root = _parse(xml)
        locs = [el.text for el in root.iterfind("s:url/image:image/image:loc", _NS)]
        assert "<script>" not in xml and "<tag>" not in xml and "<x/>" not in xml
        assert locs == [
            "https://example.com/a.jpg?x=1&y=2%22%3E%3Cscript%3Ealert(1)%3C/script%3E",
            "https://cdn.example.net/b.jpg?q=%3Ctag%3E&amp;'",
            "https://example.com/d.jpg]]%3E%3Cx/%3E",
        ]  # the control characters of the third value drop it
        assert "&amp;y=2" in xml  # entity-escaped in the file, decoded by the parser

    def test_hostile_file_name(self):
        Gallery.objects.create(slug="g", cover='covers/"><b>&x.jpg')
        root = _parse(_render(_sitemap(lambda: Gallery.objects.all(), image_fields=("cover",))))
        assert (
            root.find("s:url/image:image/image:loc", _NS).text
            == "https://example.com/media/covers/%22%3E%3Cb%3E%26x.jpg"
        )


class TestQueries:
    def _seed(self, count=30, photos=3, start=0):
        rows = [Article(title=f"A{i}", slug=f"a{i}") for i in range(start, start + count)]
        articles = Article.objects.bulk_create(rows)
        ArticlePhoto.objects.bulk_create(
            [
                ArticlePhoto(article=article, image=f"photos/{article.slug}-{n}.jpg")
                for article in Article.objects.filter(slug__in=[a.slug for a in articles])
                for n in range(photos)
            ]
        )

    @staticmethod
    def _gallery_sitemap(**attrs):
        return _sitemap(
            Article.objects.all,
            lambda item: [photo.image for photo in item.photos.all()],
            entry_prefetch_related=("photos",),
            **attrs,
        )

    @staticmethod
    def _count(sitemap):
        _urls(_sitemap(Article.objects.all, image_fields=()))  # warm: the sites app caches the Site lookup
        with CaptureQueriesContext(connection) as ctx:
            urls = _urls(sitemap)
        return urls, len(ctx.captured_queries)

    def test_gallery_costs_one_query_per_page(self, django_assert_num_queries):
        self._seed()
        _urls_without, without = self._count(_sitemap(Article.objects.all, image_fields=()))
        with django_assert_num_queries(without + 1):
            urls = _urls(self._gallery_sitemap())
        assert [len(url["images"]) for url in urls] == [3] * 30
        assert urls[0]["images"][0].loc.startswith("https://example.com/media/photos/")

    def test_queries_do_not_grow_with_the_page(self):
        self._seed(count=10)
        _urls10, small = self._count(self._gallery_sitemap())
        self._seed(count=90, start=10)
        urls, large = self._count(self._gallery_sitemap())
        assert len(urls) == 100
        assert large == small

    def test_pages_without_images_cost_nothing_extra(self, django_assert_num_queries):
        self._seed(photos=0)
        _urls_none, without = self._count(_sitemap(Article.objects.all, image_fields=()))
        with django_assert_num_queries(without):
            _urls(_sitemap(Article.objects.all))  # default image_fields, no prefetch
        with django_assert_num_queries(without + 1):
            urls = _urls(self._gallery_sitemap())  # one prefetch query, no rows
        assert all(url["images"] == [] for url in urls)

    def test_later_keyset_page(self, django_assert_num_queries):
        self._seed(count=25)
        sitemap = self._gallery_sitemap(limit=10)
        pages = sitemap._seo_pages()
        assert pages.num_pages == 3
        self._count(sitemap)  # warm
        without = CaptureQueriesContext(connection)
        with without:
            sitemap_plain = _sitemap(Article.objects.all, image_fields=(), limit=10)
            sitemap_plain._seo_get_urls(3, _SITE, "https", bounds=pages.bounds)
        with django_assert_num_queries(len(without) + 1):
            urls = self._gallery_sitemap(limit=10)._seo_get_urls(3, _SITE, "https", bounds=pages.bounds)
        assert [len(url["images"]) for url in urls] == [3] * 5
        assert urls[0]["images"][0].loc == "https://example.com/media/photos/a20-0.jpg"

    def test_only_listed_items_are_prefetched(self):
        self._seed(count=5)
        seen = []

        def prefetch(self, items):
            seen.extend(item.slug for item in items)

        sitemap = _sitemap(
            Article.objects.order_by("pk"),
            lambda item: [],
            include_item=lambda self, item: item.slug != "a1",
            prefetch_entries=prefetch,
        )
        _urls(sitemap)
        assert seen == ["a0", "a2", "a3", "a4"]

    def test_seo_metadata_reuses_the_page_resolution(self, monkeypatch):
        calls = []
        original = Resolver.compute

        def counting(self, context):
            calls.append(context)
            return original(self, context)

        monkeypatch.setattr(Resolver, "compute", counting)

        class _WithOg(_Item):
            def get_seo_metadata(self, context=None):
                return SeoMetadata.partial(og_image=f"/og/{self.slug}.png")

        def images(item):
            return [sitemap.seo_metadata(item).og.get("image")]

        sitemap = _sitemap([_WithOg("a"), _WithOg("b")], images)
        assert _image_locs(sitemap) == [["https://example.com/og/a.png"], ["https://example.com/og/b.png"]]
        assert len(calls) == 2


class TestI18n:
    def test_images_per_language_url(self):
        from django.utils import translation

        class _Lang(_Item):
            def get_absolute_url(self):
                return f"/{translation.get_language()}/x/"

        sitemap = _sitemap(
            [_Lang("a")],
            lambda item: [f"/img/{translation.get_language()}.jpg"],
            i18n=True,
            languages=["en", "th"],
        )
        assert _image_locs(sitemap) == [["https://example.com/img/en.jpg"], ["https://example.com/img/th.jpg"]]


class TestBuild:
    def test_static_files_carry_images(self, tmp_path, settings):
        from seo_suite.sitemaps.build import SitemapBuilder

        Gallery.objects.create(slug="g", cover="covers/a.jpg")
        settings.SEO_SUITE = {
            **getattr(settings, "SEO_SUITE", {}),
            "SITEMAPS": {"galleries": "tests.test_sitemap_images.GallerySitemap"},
        }
        SitemapBuilder(tmp_path, "https://example.com/").run()
        page = (tmp_path / "sitemap-galleries-1.xml").read_text()
        root = _parse(page)
        assert root.find("s:url/image:image/image:loc", _NS).text == "https://example.com/media/covers/a.jpg"


class GallerySitemap(SeoSitemap):
    image_fields = ("cover",)

    def items(self):
        return Gallery.objects.all()


class TestSharedUrlRules:
    """Rules added with video entries apply to images too (shared ``entry_url``/``is_signed_url``)."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example.net/a.jpg?ks=djJ8MTIz",
            "https://cdn.example.net/a.jpg?token=eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjF9.c2ln",
            "https://cdn.example.net/a.jpg?sig=abc&e=1",
            "https://cdn.example.net/a.jpg?access_token=opaque",
        ],
    )
    def test_new_signatures_drop_images(self, url):
        assert _image_locs(_sitemap([_Item("a")], lambda item: [url, "/ok.jpg"])) == [["https://example.com/ok.jpg"]]

    @pytest.mark.parametrize(
        ("value", "written"),
        [
            ("https://bücher.example/a.jpg", "https://xn--bcher-kva.example/a.jpg"),
            ("https://straße.de/a.jpg", None),
            ("https://cdn.example.net:0/a.jpg", None),
            ("https://good.example\\.evil.example/a.jpg", None),
        ],
    )
    def test_hosts(self, value, written):
        assert _image_locs(_sitemap([_Item("a")], lambda item: [value])) == [[written] if written else []]
