"""JSON-LD schema profile library, declarative enablement, and serialization."""

import datetime
import json

import pytest

from seo_suite.providers import Context
from seo_suite.providers.model_mixin import SeoModelMixin
from seo_suite.schema import build_profiles, default_serializer, schema_registry
from seo_suite.schema.registry import SchemaProfile

CTX = Context(path="/")


class _FakeArticle:
    headline = "Big News"
    summary = "Something happened"
    image = "/img/news.jpg"
    date_published = datetime.date(2026, 1, 2)
    updated_at = datetime.datetime(2026, 1, 3, 12, 0, 0)
    author = "Jane Doe"

    def get_absolute_url(self):
        return "/news/big/"


class TestFreeProfilesRegistered:
    def test_all_free_profiles_present(self):
        for key in ["WebPage", "WebSite", "Organization", "Person", "BreadcrumbList", "Article", "FAQPage", "Product"]:
            assert key in schema_registry


class TestWebPage:
    def test_webpage_basic(self):
        blocks = build_profiles(["WebPage"], _FakeArticle(), CTX)
        assert len(blocks) == 1
        wp = blocks[0]
        assert wp["@type"] == "WebPage"
        assert wp["@context"] == "https://schema.org"
        assert wp["name"] == "Big News"
        assert wp["url"] == "/news/big/"


class TestArticle:
    def test_article_fields(self):
        block = build_profiles(["Article"], _FakeArticle(), CTX)[0]
        assert block["@type"] == "Article"
        assert block["headline"] == "Big News"
        assert block["description"] == "Something happened"
        assert block["image"] == "/img/news.jpg"
        assert block["datePublished"] == "2026-01-02"
        assert block["dateModified"] == "2026-01-03T12:00:00"
        assert block["author"] == {"@type": "Person", "name": "Jane Doe"}


class TestBreadcrumbList:
    def test_from_get_breadcrumbs_tuples(self):
        class _Obj:
            def get_breadcrumbs(self):
                return [("Home", "/"), ("News", "/news/"), ("Big", "/news/big/")]

        block = build_profiles(["BreadcrumbList"], _Obj(), CTX)[0]
        assert block["@type"] == "BreadcrumbList"
        assert len(block["itemListElement"]) == 3
        assert block["itemListElement"][0] == {
            "@type": "ListItem",
            "position": 1,
            "name": "Home",
            "item": "/",
        }

    def test_skipped_when_no_breadcrumbs(self):
        assert build_profiles(["BreadcrumbList"], object(), CTX) == []


class TestFAQPage:
    def test_from_get_faqs_dicts(self):
        class _Obj:
            def get_faqs(self):
                return [{"question": "Q1?", "answer": "A1"}, {"q": "Q2?", "a": "A2"}]

        block = build_profiles(["FAQPage"], _Obj(), CTX)[0]
        assert block["@type"] == "FAQPage"
        assert len(block["mainEntity"]) == 2
        assert block["mainEntity"][0]["acceptedAnswer"]["text"] == "A1"


class TestProduct:
    def test_product_with_offer(self):
        class _Obj:
            name = "Gadget"
            description = "A nice gadget"
            sku = "SKU1"
            price = "19.99"
            currency = "USD"
            availability = "https://schema.org/InStock"

        block = build_profiles(["Product"], _Obj(), CTX)[0]
        assert block["name"] == "Gadget"
        assert block["sku"] == "SKU1"
        assert block["offers"] == {
            "@type": "Offer",
            "price": "19.99",
            "priceCurrency": "USD",
            "availability": "https://schema.org/InStock",
        }


class TestOverrideHook:
    def test_get_schema_data_overrides_fields(self):
        class _Obj:
            title = "Original"

            def get_schema_data(self, key, context=None):
                if key == "WebPage":
                    return {"name": "Overridden", "extra": "x"}
                return {}

        block = build_profiles(["WebPage"], _Obj(), CTX)[0]
        assert block["name"] == "Overridden"
        assert block["extra"] == "x"


class TestImageHook:
    IMAGE_OBJECT = {
        "@type": "ImageObject",
        "contentUrl": "https://example.com/media/originals/foo.jpg",
        "thumbnailUrl": "https://example.com/media/cache/foo_400x300.jpg",
        "width": 2400,
        "height": 1600,
    }

    def test_hook_value_emitted_verbatim_and_overrides_convention(self):
        image_object = self.IMAGE_OBJECT

        class _Obj:
            headline = "Big News"
            image = "/img/convention.jpg"  # convention bare string, should be overridden

            def get_schema_image(self, key, context=None):
                return image_object

        block = build_profiles(["Article"], _Obj(), CTX)[0]
        assert block["image"] == image_object

    def test_hook_is_a_per_profile_switch(self):
        image_object = self.IMAGE_OBJECT

        class _Obj:
            headline = "Big News"
            name = "Big News"

            def get_schema_image(self, key, context=None):
                return image_object if key == "Article" else None

        article, product = build_profiles(["Article", "Product"], _Obj(), CTX)
        assert article["image"] == image_object
        assert "image" not in product  # switched off for Product, no convention image present

    def test_hook_returning_none_falls_back_to_convention(self):
        class _Obj:
            headline = "Big News"
            image = "/img/convention.jpg"

            def get_schema_image(self, key, context=None):
                return None

        block = build_profiles(["Article"], _Obj(), CTX)[0]
        assert block["image"] == "/img/convention.jpg"

    def test_hook_works_on_any_profile(self):
        image_object = self.IMAGE_OBJECT

        class _Obj:
            full_name = "Jane Doe"

            def get_schema_image(self, key, context=None):
                return image_object

        block = build_profiles(["Person"], _Obj(), CTX)[0]
        assert block["image"] == image_object

    def test_no_hook_leaves_behaviour_unchanged(self):
        class _Obj:
            headline = "Big News"
            image = "/img/convention.jpg"

        block = build_profiles(["Article"], _Obj(), CTX)[0]
        assert block["image"] == "/img/convention.jpg"

    def test_get_schema_data_still_wins_over_image_hook(self):
        class _Obj:
            headline = "Big News"

            def get_schema_image(self, key, context=None):
                return {"@type": "ImageObject", "contentUrl": "from-hook"}

            def get_schema_data(self, key, context=None):
                return {"image": "from-get-schema-data"}

        block = build_profiles(["Article"], _Obj(), CTX)[0]
        assert block["image"] == "from-get-schema-data"


class TestUnknownProfile:
    def test_unknown_key_skipped(self):
        assert build_profiles(["DoesNotExist"], _FakeArticle(), CTX) == []


class TestDeclarativeEnablement:
    def test_model_mixin_builds_jsonld_from_profiles(self):
        class FakeArticleModel(SeoModelMixin):
            SEO_SCHEMA_PROFILES = ["Article"]
            headline = "Declared"
            summary = "desc"

            def get_absolute_url(self):
                return "/a/"

        md = FakeArticleModel().get_seo_metadata(CTX)
        assert isinstance(md.jsonld, list)
        assert md.jsonld[0]["@type"] == "Article"
        assert md.jsonld[0]["headline"] == "Declared"

    def test_no_profiles_means_no_jsonld(self):
        from seo_suite.metadata import UNSET

        class Plain(SeoModelMixin):
            title = "x"

        assert Plain().get_seo_metadata(CTX).jsonld is UNSET


class TestSerializer:
    def test_default_serializer_produces_valid_json(self):
        out = default_serializer({"@type": "WebPage", "name": "Hi & Bye"})
        # & is escaped to unicode; still valid JSON
        assert json.loads(out) == {"@type": "WebPage", "name": "Hi & Bye"}

    def test_serializer_escapes_angle_brackets(self):
        out = default_serializer({"x": "</script>"})
        assert "</script>" not in out
        assert "\\u003c" in out


class TestRegistryNamespacing:
    def test_register_namespaced_profile(self):
        class ShopProduct(SchemaProfile):
            key = "shop:Product"

            def build(self, obj, context):
                return {"@type": "Product", "shop": True}

        schema_registry.register(ShopProduct())
        try:
            block = build_profiles(["shop:Product"], object(), CTX)[0]
            assert block["shop"] is True
            # free Product still independent
            assert "shop:Product" in schema_registry
        finally:
            schema_registry.unregister("shop:Product")


def plain_str_serializer(data):
    """A custom serializer that returns an ordinary (unsafe) ``str``."""
    return json.dumps(data)


class TestCustomSerializerContract:
    def test_plain_str_serializer_renders_valid_json(self):
        import re

        from django.template import Context as TplContext
        from django.template import Template
        from django.test import override_settings

        from seo_suite.metadata import SeoMetadata

        data = {"@type": "WebPage", "name": 'He said "hi" </script><b>&'}
        seo = SeoMetadata.partial(jsonld=[data]).finalize()
        with override_settings(SEO_SUITE={"JSONLD_SERIALIZER": "tests.test_schema.plain_str_serializer"}):
            out = Template("{% load seo_suite %}{% seo_jsonld %}").render(TplContext({"seo": seo}))
        assert "&quot;" not in out
        bodies = re.findall(r'<script type="application/ld\+json">(.*?)</script>', out, re.S)
        assert len(bodies) == 1
        assert "</script" not in bodies[0]
        assert json.loads(bodies[0]) == data

    def test_safe_string_result_passed_through(self):
        from django.test import override_settings

        from seo_suite.schema import render_jsonld_blocks

        with override_settings(SEO_SUITE={"JSONLD_SERIALIZER": "seo_suite.schema.default_serializer"}):
            blocks = render_jsonld_blocks([{"x": "a&b"}])
        assert blocks == [default_serializer({"x": "a&b"})]


class TestSchemaHookArity:
    def test_two_arg_hook_raising_type_error_called_once_and_logged(self, caplog):
        calls = []

        class _Obj:
            title = "T"

            def get_schema_data(self, key, context):
                calls.append((key, context))
                raise TypeError("bug inside the hook")

        with caplog.at_level("ERROR", logger="seo_suite"):
            block = build_profiles(["WebPage"], _Obj(), CTX)[0]
        assert len(calls) == 1
        assert block["name"] == "T"
        assert any(r.name == "seo_suite" and r.levelname == "ERROR" for r in caplog.records)

    def test_two_arg_image_hook_raising_type_error_called_once(self, caplog):
        calls = []

        class _Obj:
            title = "T"

            def get_schema_image(self, key, context):
                calls.append(key)
                raise TypeError("bug inside the hook")

        with caplog.at_level("ERROR", logger="seo_suite"):
            block = build_profiles(["WebPage"], _Obj(), CTX)[0]
        assert calls == ["WebPage"]
        assert "image" not in block
        assert any(r.name == "seo_suite" and r.levelname == "ERROR" for r in caplog.records)

    def test_one_arg_hook_still_supported(self):
        class _Obj:
            title = "T"

            def get_schema_data(self, key):
                return {"name": f"one-arg {key}"}

        assert build_profiles(["WebPage"], _Obj(), CTX)[0]["name"] == "one-arg WebPage"

    def test_varargs_hook_gets_context(self):
        seen = []

        class _Obj:
            title = "T"

            def get_schema_data(self, *args):
                seen.append(args)
                return {}

        build_profiles(["WebPage"], _Obj(), CTX)
        assert seen == [("WebPage", CTX)]


@pytest.mark.django_db
class TestDefaultSchemaProfiles:
    """``DEFAULT_SCHEMA_PROFILES`` adds JSON-LD at the global layer, without duplicates."""

    SETTINGS = {"DEFAULTS": {"title_suffix": " | Example"}, "DEFAULT_SCHEMA_PROFILES": ["WebSite"]}

    @staticmethod
    def _types(result):
        return [block.get("@type") for block in result.jsonld or []]

    def _resolve(self, **ctx_kwargs):
        from django.test import override_settings

        from seo_suite.resolver import get_resolver

        with override_settings(SEO_SUITE=self.SETTINGS):
            return get_resolver().resolve(Context(path="/", **ctx_kwargs))

    def test_model_less_page_gets_default_profile(self):
        result = self._resolve()
        assert self._types(result) == ["WebSite"]
        # DEFAULTS still apply in the same layer
        assert result.title_suffix == " | Example"

    def test_object_page_gets_default_profile_next_to_its_own(self):
        class ArticleObj(SeoModelMixin):
            SEO_SCHEMA_PROFILES = ["Article"]
            headline = "Declared"

        result = self._resolve(object=ArticleObj())
        assert sorted(self._types(result)) == ["Article", "WebSite"]

    def test_object_listing_the_default_profile_carries_it_once(self):
        class SiteObj(SeoModelMixin):
            SEO_SCHEMA_PROFILES = ["WebSite", "Article"]
            headline = "Declared"

        result = self._resolve(object=SiteObj())
        assert self._types(result).count("WebSite") == 1

    def test_view_listing_the_default_profile_carries_it_once(self):
        from seo_suite.providers.view_mixin import SeoViewMixin

        class View(SeoViewMixin):
            seo_schema_profiles = ["WebSite"]

        result = self._resolve(view=View())
        assert self._types(result).count("WebSite") == 1

    def test_empty_setting_adds_nothing(self):
        from django.test import override_settings

        from seo_suite.resolver import get_resolver

        with override_settings(SEO_SUITE={"DEFAULT_SCHEMA_PROFILES": []}):
            result = get_resolver().resolve(Context(path="/"))
        assert not result.jsonld


class TestAbsoluteSchemaUrls:
    """Schema URLs follow CANONICAL_DOMAIN / FORCE_HTTPS_CANONICAL."""

    @staticmethod
    def _ctx(secure=False):
        from django.test import RequestFactory

        return Context(request=RequestFactory().get("/", secure=secure))

    def test_article_image_absolute(self):
        block = build_profiles(["Article"], _FakeArticle(), self._ctx())[0]
        assert block["image"] == "https://testserver/img/news.jpg"
        assert block["mainEntityOfPage"] == "https://testserver/news/big/"

    def test_product_image_absolute(self):
        class _Obj:
            name = "Widget"
            image = "/img/w.png"

        block = build_profiles(["Product"], _Obj(), self._ctx())[0]
        assert block["image"] == "https://testserver/img/w.png"

    def test_article_image_canonical_domain_without_request(self):
        from django.test import override_settings

        with override_settings(SEO_SUITE={"CANONICAL_DOMAIN": "example.com"}):
            block = build_profiles(["Article"], _FakeArticle(), Context())[0]
        assert block["image"] == "https://example.com/img/news.jpg"
        assert block["mainEntityOfPage"] == "https://example.com/news/big/"

    def test_cdn_image_keeps_host(self):
        class _Obj(_FakeArticle):
            image = "//cdn.example.com/a.png"

        block = build_profiles(["Article"], _Obj(), self._ctx())[0]
        assert block["image"] == "https://cdn.example.com/a.png"

    def test_schema_image_hook_value_stays_verbatim(self):
        class _Obj(_FakeArticle):
            def get_schema_image(self, key, context=None):
                return "/img/hook.jpg"

        block = build_profiles(["Article"], _Obj(), self._ctx())[0]
        assert block["image"] == "/img/hook.jpg"

    def test_breadcrumb_items_absolute(self):
        class _Obj:
            def get_breadcrumbs(self):
                return [("Home", "/"), ("Blog", "https://other.example.org/blog/")]

        block = build_profiles(["BreadcrumbList"], _Obj(), self._ctx())[0]
        items = [el["item"] for el in block["itemListElement"]]
        assert items == ["https://testserver/", "https://other.example.org/blog/"]

    def test_website_and_organization_url_follow_canonical_domain(self):
        from django.test import override_settings

        with override_settings(SEO_SUITE={"CANONICAL_DOMAIN": "example.com"}):
            website, org = build_profiles(["WebSite", "Organization"], object(), self._ctx())
            no_request = build_profiles(["WebSite"], object(), Context())[0]
        assert website["url"] == "https://example.com/"
        assert org["url"] == "https://example.com/"
        assert no_request["url"] == "https://example.com/"

    def test_website_url_forced_https_for_http_request(self):
        website = build_profiles(["WebSite"], object(), self._ctx(secure=False))[0]
        assert website["url"] == "https://testserver/"

    def test_website_url_request_scheme_without_force_https(self):
        from django.test import override_settings

        with override_settings(SEO_SUITE={"FORCE_HTTPS_CANONICAL": False}):
            website = build_profiles(["WebSite"], object(), self._ctx(secure=False))[0]
        assert website["url"] == "http://testserver/"

    def test_website_without_request_or_domain_has_no_url(self):
        website = build_profiles(["WebSite"], object(), Context())[0]
        assert "url" not in website
