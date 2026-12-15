"""Every emitted URL follows CANONICAL_DOMAIN / FORCE_HTTPS_CANONICAL."""

import pytest
from django.test import RequestFactory, override_settings

from seo_suite.canonical import absolutize, make_canonicalizer
from seo_suite.context import resolve_seo
from seo_suite.providers import Context
from seo_suite.providers.model_mixin import SeoModelMixin

pytestmark = pytest.mark.django_db


class _ImageObj(SeoModelMixin):
    def __init__(self, image):
        self.og_image = image
        self.title = "T"


def _request(path="/x/", secure=False):
    return RequestFactory().get(path, secure=secure)


class TestCanonicalizer:
    def test_protocol_relative_keeps_host_and_gets_https(self):
        canon = make_canonicalizer(Context(request=_request()))
        assert canon("//cdn.example.com/a.png") == "https://cdn.example.com/a.png"

    @override_settings(SEO_SUITE={"FORCE_HTTPS_CANONICAL": False})
    def test_protocol_relative_unchanged_without_force_https(self):
        canon = make_canonicalizer(Context(request=_request()))
        assert canon("//cdn.example.com/a.png") == "//cdn.example.com/a.png"

    def test_absolutize_leaves_non_strings_empty_and_data_urls(self):
        ctx = Context(request=_request())
        image_object = {"@type": "ImageObject", "url": "/a.png"}
        assert absolutize(image_object, ctx) is image_object
        assert absolutize(None, ctx) is None
        assert absolutize("", ctx) == ""
        assert absolutize("data:image/png;base64,AAAA", ctx) == "data:image/png;base64,AAAA"

    def test_absolutize_relative(self):
        assert absolutize("/a.png", Context(request=_request())) == "https://testserver/a.png"

    def test_absolutize_without_request_or_domain_is_unchanged(self):
        assert absolutize("/a.png", Context()) == "/a.png"

    @override_settings(SEO_SUITE={"CANONICAL_DOMAIN": "example.com"})
    def test_absolutize_canonical_domain_without_request(self):
        assert absolutize("/a.png", Context()) == "https://example.com/a.png"


class TestSocialImagesThroughResolver:
    def test_relative_image_becomes_absolute(self):
        md = resolve_seo(_request(), obj=_ImageObj("/media/a.png"))
        assert md.og["image"] == "https://testserver/media/a.png"
        assert md.twitter["image"] == "https://testserver/media/a.png"

    @override_settings(SEO_SUITE={"CANONICAL_DOMAIN": "example.com"})
    def test_canonical_domain_used(self):
        md = resolve_seo(_request(), obj=_ImageObj("/media/a.png"))
        assert md.og["image"] == "https://example.com/media/a.png"
        assert md.twitter["image"] == "https://example.com/media/a.png"

    @pytest.mark.parametrize(
        "image",
        ["https://cdn.example.com/a.png", "//cdn.example.com/a.png"],
    )
    def test_cdn_image_keeps_host(self, image):
        md = resolve_seo(_request(), obj=_ImageObj(image))
        assert md.og["image"] == "https://cdn.example.com/a.png"
        assert md.twitter["image"] == "https://cdn.example.com/a.png"

    @override_settings(SEO_SUITE={"FORCE_HTTPS_CANONICAL": False})
    def test_request_scheme_without_force_https(self):
        md = resolve_seo(_request(), obj=_ImageObj("/media/a.png"))
        assert md.og["image"] == "http://testserver/media/a.png"
