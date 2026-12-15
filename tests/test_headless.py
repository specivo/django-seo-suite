"""Headless data: to_data, resolve_data, SeoMetadataView and check E045."""

from __future__ import annotations

import datetime
import json
import logging
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import django
import pytest
from django.apps import apps
from django.core.checks import Error
from django.test import RequestFactory, override_settings
from django.utils.functional import lazy
from django.utils.safestring import SafeString, mark_safe

from seo_suite import headless
from seo_suite.checks import check_headless_fields
from seo_suite.headless import DEFAULT_FIELDS, SCHEMA_VERSION, resolve_data, to_data
from seo_suite.metadata import HreflangAlt, SeoMetadata
from seo_suite.providers import Context, Provider
from seo_suite.providers.registry import provider_registry
from seo_suite.schema.registry import schema_registry
from tests import headless_urls
from tests.testapp.models import Author, Page, Post

pytestmark = pytest.mark.django_db

SEOPATH = apps.is_installed("seo_suite.contrib.seopath")
needs_seopath = pytest.mark.skipif(not SEOPATH, reason="seopath contrib app not installed")
#: Queries of one path-rule lookup (PathProvider), when that app is installed.
PATH_RULE_QUERIES = 1 if SEOPATH else 0

TEST_SETTINGS = {"DEFAULTS": {"title_suffix": " | Example", "robots": "index,follow"}}

_lazy_str = lazy(lambda text: text, str)


def _full_metadata():
    return SeoMetadata.partial(
        title="Hello",
        title_suffix=" | Site",
        h1="Hello H1",
        meta_description="About hello",
        meta_keywords="a, b",
        robots="index,follow",
        canonical_url="https://example.com/hello/",
        hreflang=[
            HreflangAlt("en", "https://example.com/hello/"),
            HreflangAlt("ru", "https://example.com/ru/hello/"),
            HreflangAlt("x-default", "https://example.com/hello/"),
        ],
        og={"type": "article", "image": "https://example.com/i.png"},
        twitter={"site": "@example"},
        jsonld=[{"@context": "https://schema.org", "@type": "WebPage", "name": "Hello"}],
        extra_head=[mark_safe('<meta name="secret" content="x">')],
    ).finalize()


@pytest.fixture
def seen():
    headless_urls.SEEN.clear()
    return headless_urls.SEEN


@pytest.fixture
def urls():
    with override_settings(ROOT_URLCONF="tests.headless_urls"):
        yield


# ------------------------------------------------------------------- to_data


class TestToDataSchema:
    def test_full_metadata_keys_types_and_order(self):
        data = to_data(_full_metadata())
        assert list(data) == ["version", *DEFAULT_FIELDS]
        assert data["version"] == SCHEMA_VERSION == 1
        assert data["title"] == "Hello"
        assert data["full_title"] == "Hello | Site"
        assert data["h1"] == "Hello H1"
        assert data["description"] == "About hello"
        assert data["robots"] == "index, follow"
        assert data["noindex"] is False
        assert data["canonical"] == "https://example.com/hello/"
        assert data["hreflang"] == [
            {"lang": "en", "href": "https://example.com/hello/"},
            {"lang": "ru", "href": "https://example.com/ru/hello/"},
            {"lang": "x-default", "href": "https://example.com/hello/"},
        ]
        assert data["og"]["type"] == "article"
        assert data["og"]["image"] == "https://example.com/i.png"
        assert data["og"]["title"] == "Hello"
        assert data["twitter"]["card"] == "summary_large_image"
        assert data["jsonld"] == [{"@context": "https://schema.org", "@type": "WebPage", "name": "Hello"}]
        assert "keywords" not in data
        assert "title_suffix" not in data
        json.dumps(data, allow_nan=False)

    def test_empty_metadata_has_every_key_with_no_value(self):
        data = to_data(SeoMetadata().finalize())
        assert data == {
            "version": 1,
            "title": None,
            "full_title": None,
            "h1": None,
            "description": None,
            "robots": None,
            "noindex": False,
            "canonical": None,
            "hreflang": [],
            "og": {},
            "twitter": {"card": "summary"},
            "jsonld": [],
        }

    def test_explicit_empty_strings_become_none(self):
        data = to_data(SeoMetadata.partial(title="", meta_description="", robots="").finalize())
        assert data["title"] is None
        assert data["description"] is None
        assert data["robots"] is None

    def test_noindex_follows_the_structured_robots_value(self):
        data = to_data(SeoMetadata.partial(robots={"index": False}).finalize())
        assert data["robots"] == "noindex"
        assert data["noindex"] is True
        assert to_data(SeoMetadata.partial(robots="none").finalize())["noindex"] is True

    def test_makes_no_queries(self, django_assert_num_queries):
        metadata = _full_metadata()
        with django_assert_num_queries(0):
            to_data(metadata)


class TestNeverExposed:
    def test_extra_head_is_absent(self):
        data = to_data(_full_metadata(), fields=FIELDS_ALL)
        assert "extra_head" not in data
        assert "secret" not in json.dumps(data)

    def test_extra_head_requested_by_argument_is_refused(self):
        with pytest.raises(ValueError, match="extra_head"):
            to_data(_full_metadata(), fields=["title", "extra_head"])

    @override_settings(SEO_SUITE={**TEST_SETTINGS, "HEADLESS_FIELDS": ["title", "extra_head"]})
    def test_extra_head_in_the_setting_is_left_out(self, rf):
        data = resolve_data(rf.get("/"))
        assert list(data) == ["version", "title"]


FIELDS_ALL = list(headless.FIELDS)


class TestFields:
    def test_argument_narrows_and_keeps_schema_order(self):
        data = to_data(_full_metadata(), fields=["canonical", "title", "version"])
        assert list(data) == ["version", "title", "canonical"]

    def test_optional_keys_by_name(self):
        data = to_data(_full_metadata(), fields=["keywords", "title_suffix"])
        assert data == {"version": 1, "keywords": "a, b", "title_suffix": " | Site"}

    def test_unknown_name_is_refused(self):
        with pytest.raises(ValueError, match="titel"):
            to_data(_full_metadata(), fields=["titel"])

    def test_string_is_refused(self):
        with pytest.raises(TypeError):
            to_data(_full_metadata(), fields="title")

    @override_settings(SEO_SUITE={**TEST_SETTINGS, "HEADLESS_FIELDS": ["title", "og"]})
    def test_setting_narrows_resolve_data(self, rf):
        assert list(resolve_data(rf.get("/"))) == ["version", "title", "og"]

    @override_settings(SEO_SUITE={**TEST_SETTINGS, "HEADLESS_FIELDS": ["title"]})
    def test_to_data_does_not_read_the_setting(self):
        assert list(to_data(_full_metadata())) == ["version", *DEFAULT_FIELDS]

    @override_settings(SEO_SUITE={**TEST_SETTINGS, "HEADLESS_FIELDS": ["title"]})
    def test_argument_wins_over_setting(self, rf):
        assert list(resolve_data(rf.get("/"), fields=["h1"])) == ["version", "h1"]

    @pytest.mark.parametrize("value", ["title", 5, {"title": True}])
    def test_malformed_setting_serves_the_defaults(self, rf, value):
        with override_settings(SEO_SUITE={**TEST_SETTINGS, "HEADLESS_FIELDS": value}):
            assert list(resolve_data(rf.get("/"))) == ["version", *DEFAULT_FIELDS]

    @override_settings(SEO_SUITE={**TEST_SETTINGS, "HEADLESS_FIELDS": ["title", ["h1"], None]})
    def test_unhashable_entries_in_the_setting_do_not_break(self, rf):
        assert list(resolve_data(rf.get("/"))) == ["version", "title"]

    def test_reserved_view_keys_are_not_data_keys(self):
        assert not headless.RESERVED_KEYS & set(headless.FIELDS)
        with pytest.raises(ValueError):
            to_data(_full_metadata(), fields=["partial"])


class _Odd:
    def __str__(self):
        return "odd value"


class TestJsonSafe:
    def test_lazy_safe_date_decimal_uuid_values(self):
        when = datetime.datetime(2026, 12, 15, 10, 30, tzinfo=datetime.timezone.utc)
        metadata = SeoMetadata.partial(
            title=_lazy_str("Lazy title"),
            meta_description=SafeString("Safe <b>description</b>"),
            canonical_url=_lazy_str("/lazy/"),
            og={"title": SafeString("OG"), "updated_time": when, "image:width": 1200},
            twitter={"label1": _lazy_str("Price"), "data1": Decimal("9.90")},
            jsonld=[
                {
                    "@type": "Event",
                    "startDate": datetime.date(2026, 12, 31),
                    "doorTime": datetime.time(19, 0),
                    "identifier": UUID("12345678-1234-5678-1234-567812345678"),
                    "offers": ({"price": Decimal("10.50")},),
                    "keywords": frozenset({"one"}),
                    "rating": float("nan"),
                    "weight": float("inf"),
                    "extra": _Odd(),
                    "name": _lazy_str("Lazy name"),
                    1: "int key",
                }
            ],
        ).finalize()
        data = to_data(metadata)
        assert type(data["title"]) is str and data["title"] == "Lazy title"
        assert type(data["description"]) is str and data["description"] == "Safe <b>description</b>"
        assert type(data["og"]["title"]) is str
        assert data["og"]["updated_time"] == "2026-12-15T10:30:00+00:00"
        assert data["og"]["image:width"] == 1200
        assert data["twitter"]["label1"] == "Price"
        assert data["twitter"]["data1"] == "9.90"
        block = data["jsonld"][0]
        assert block["startDate"] == "2026-12-31"
        assert block["doorTime"] == "19:00:00"
        assert block["identifier"] == "12345678-1234-5678-1234-567812345678"
        assert block["offers"] == [{"price": "10.50"}]
        assert block["keywords"] == ["one"]
        assert block["rating"] is None and block["weight"] is None
        assert block["extra"] == "odd value"
        assert block["name"] == "Lazy name"
        assert block["1"] == "int key"
        json.dumps(data, allow_nan=False)

    def test_branching_cycle_stops_at_once(self):
        cyclic: dict = {}
        cyclic["a"] = cyclic["b"] = cyclic
        metadata = SeoMetadata.partial(jsonld=[cyclic]).finalize()
        assert to_data(metadata)["jsonld"] == []  # the first branch hits the depth limit; no 2**32 walk

    def test_cyclic_jsonld_block_is_dropped_and_logged(self, caplog):
        cyclic: dict = {"@type": "Thing"}
        cyclic["self"] = cyclic
        metadata = SeoMetadata.partial(jsonld=[cyclic, {"@type": "WebPage"}]).finalize()
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            data = to_data(metadata)
        assert data["jsonld"] == [{"@type": "WebPage"}]
        assert "nested deeper" in caplog.text

    def test_unreadable_value_gives_the_empty_value_and_logs(self, caplog):
        class Broken:
            def __str__(self):
                raise RuntimeError("boom")

        metadata = SeoMetadata.partial(title="Fine").finalize()
        metadata.og = {"title": Broken()}
        metadata.h1 = Broken()
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            data = to_data(metadata)
        assert data["title"] == "Fine"
        assert data["og"] == {}
        assert data["h1"] is None
        assert "could not read 'og'" in caplog.text

    def test_one_unreadable_jsonld_block_keeps_the_others(self, caplog):
        class Broken:
            def __str__(self):
                raise RuntimeError("boom")

        metadata = SeoMetadata.partial(jsonld=[{"x": Broken()}, {"@type": "WebPage"}]).finalize()
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            assert to_data(metadata)["jsonld"] == [{"@type": "WebPage"}]
        assert "JSON-LD block" in caplog.text

    def test_og_and_twitter_shape(self):
        """The inner contract of schema 1: un-prefixed property names, JSON scalars, absolute URLs."""
        data = to_data(
            SeoMetadata.partial(
                title="T", canonical_url="/t/", og={"image": "/i.png", "image:width": 1200}, twitter={"site": "@x"}
            ).finalize(canonicalizer=lambda url: url if url.startswith("https:") else "https://example.com" + url)
        )
        assert data["og"] == {
            "image": "https://example.com/i.png",
            "image:width": 1200,
            "title": "T",
            "url": "https://example.com/t/",
        }
        assert data["twitter"] == {
            "site": "@x",
            "image": "https://example.com/i.png",
            "title": "T",
            "card": "summary_large_image",
        }
        assert data["canonical"] == "https://example.com/t/"

    def test_hreflang_accepts_tuples_and_dicts_and_skips_incomplete(self):
        metadata = SeoMetadata.partial(
            hreflang=[("en", "/en/"), {"lang": "ru", "href": "/ru/"}, ("th", ""), "junk"]
        ).finalize()
        assert to_data(metadata)["hreflang"] == [{"lang": "en", "href": "/en/"}, {"lang": "ru", "href": "/ru/"}]


class TestEveryFreeSchemaProfile:
    def test_json_dumps_succeeds(self):
        author = SimpleNamespace(name="Ann", __str__=lambda self: "Ann")
        obj = SimpleNamespace(
            title=_lazy_str("A title"),
            name="A name",
            full_name="Ann Example",
            description=SafeString("A description"),
            get_absolute_url=lambda: "/things/1/",
            created=datetime.datetime(2026, 1, 2, 3, 4, tzinfo=datetime.timezone.utc),
            modified=datetime.date(2026, 2, 3),
            author=author,
            image="/media/a.png",
            sku=UUID("12345678-1234-5678-1234-567812345678"),
            brand="Brand",
            price=Decimal("12.30"),
            currency="EUR",
            breadcrumbs=[("Home", "/"), ("Things", "/things/")],
            faqs=[("Why?", _lazy_str("Because."))],
            site_name="Example",
        )
        context = Context(request=RequestFactory().get("/things/1/"), object=obj)
        keys = schema_registry.keys()
        free = {"WebPage", "WebSite", "Organization", "Person", "BreadcrumbList", "Article", "FAQPage", "Product"}
        assert free <= set(keys)
        for key in keys:
            block = schema_registry.get(key).build(obj, context)
            assert block, key
            data = to_data(SeoMetadata.partial(jsonld=[block]).finalize())
            json.dumps(data, allow_nan=False)
            assert data["jsonld"][0]["@type"], key


# --------------------------------------------------------------------- checks


class TestCheckE045:
    def _run(self, value):
        with override_settings(SEO_SUITE={**TEST_SETTINGS, "HEADLESS_FIELDS": value}):
            return check_headless_fields()

    def test_default_none_passes(self):
        assert self._run(None) == []

    def test_known_keys_pass(self):
        assert self._run(["title", "keywords", "version"]) == []

    @pytest.mark.parametrize("value", ["title", 3, {"title"}])
    def test_not_a_list(self, value):
        messages = self._run(value)
        assert [m.id for m in messages] == ["seo_suite.E045"]
        assert isinstance(messages[0], Error)

    def test_unknown_key(self):
        messages = self._run(["title", "titel"])
        assert [m.id for m in messages] == ["seo_suite.E045"]
        assert "'titel'" in messages[0].msg

    def test_extra_head(self):
        messages = self._run(["extra_head"])
        assert [m.id for m in messages] == ["seo_suite.E045"]
        assert "never exposed" in messages[0].msg


# ---------------------------------------------------------------- resolve_data


class _LanguageProvider(Provider):
    """Sets the title to the resolution language and the h1 to the resolved path."""

    priority = 35

    def provide(self, context):
        return SeoMetadata.partial(title=f"lang={context.language}", h1=f"path={context.path}")


class TestResolveData:
    def test_resolves_object_and_guard_applies(self, rf):
        page = Page.objects.create(title="A page", slug="a")
        request = rf.get("/pages/a/")
        data = resolve_data(request, obj=page)
        assert data["title"] == "A page"
        assert data["canonical"] == "https://testserver/pages/a/"
        with override_settings(SEO_SUITE={**TEST_SETTINGS, "INDEXING_GUARD": True}):
            guarded = resolve_data(request, obj=page)
        assert guarded["robots"] == "noindex, nofollow"
        assert guarded["noindex"] is True

    def test_path_retargets_the_request(self, rf):
        provider_registry.register(_LanguageProvider(), name="tests.language")
        request = rf.get("/api/articles/5/")
        data = resolve_data(request, path="/articles/foo/")
        assert data["h1"] == "path=/articles/foo/"

    def test_path_without_request(self):
        provider_registry.register(_LanguageProvider(), name="tests.language")
        data = resolve_data(path="/articles/foo/", language="ru")
        assert data["h1"] == "path=/articles/foo/"
        assert data["title"] == "lang=ru"
        assert data["canonical"] is None

    @pytest.mark.usefixtures("urls")
    def test_path_language_from_the_i18n_prefix(self, rf):
        provider_registry.register(_LanguageProvider(), name="tests.language")
        assert resolve_data(rf.get("/api/"), path="/th/local/")["title"] == "lang=th"
        assert resolve_data(path="/ru/local/")["title"] == "lang=ru"
        assert resolve_data(rf.get("/api/"), path="/th/local/", language="en")["title"] == "lang=en"

    @pytest.mark.parametrize("bad", ["articles/", "//evil.example/", "https://evil.example/", "/a/?page=2"])
    def test_bad_path_raises(self, rf, bad):
        with pytest.raises(ValueError):
            resolve_data(rf.get("/"), path=bad)

    @needs_seopath
    def test_path_rule_of_the_target_path_applies(self, rf):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/articles/foo/", title="Rule for the page")
        SeoPath.objects.create(path="/api/articles/5/", title="Rule for the endpoint")
        data = resolve_data(rf.get("/api/articles/5/"), path="/articles/foo/")
        assert data["title"] == "Rule for the page"

    def test_fields(self, rf):
        assert list(resolve_data(rf.get("/"), fields=["title"])) == ["version", "title"]


# ----------------------------------------------------------------------- view


def _get(client, path=None, **extra):
    query = {} if path is None else {"path": path}
    return client.get("/api/seo/", query, **extra)


@pytest.mark.usefixtures("urls")
class TestViewInput:
    def test_unresolvable_path_is_404_with_no_queries(self, client, django_assert_num_queries):
        with django_assert_num_queries(0):
            response = _get(client, "/no/such/page/")
        assert response.status_code == 404
        assert response.json() == {"error": "path does not resolve"}
        assert response["X-Robots-Tag"] == "noindex"

    @pytest.mark.parametrize(
        "bad", ["/%2F%2Fevil.example/x", "/%2f%2fevil.example/x", "/a%5Cb/", "/a%3Fb/", "/a%23b/", "/pages/a/?x=1"]
    )
    def test_encoded_tricks_are_400(self, client, bad):
        assert _get(client, bad).status_code == 400

    def test_options_is_noindex_too(self, client):
        response = client.options("/api/seo/")
        assert response["X-Robots-Tag"] == "noindex"

    @pytest.mark.parametrize(
        "bad",
        [
            None,
            "",
            "pages/a/",
            "//evil.example/pages/a/",
            "https://evil.example/pages/a/",
            "/pages/a/#frag",
            "/pages/\\a/",
            "/pages/a/\n",
            "/pages/%00a/",
            "/" + "a" * 2048,
        ],
    )
    def test_bad_path_is_400(self, client, bad, django_assert_num_queries):
        with django_assert_num_queries(0):
            response = _get(client, bad)
        assert response.status_code == 400
        assert "error" in response.json()

    def test_longest_accepted_path(self, client):
        assert _get(client, "/" + "a" * 2047).status_code == 404  # accepted, then does not resolve

    def test_post_is_not_allowed(self, client):
        assert client.post("/api/seo/?path=/plain/").status_code == 405

    @needs_seopath
    def test_path_rule_for_an_unresolvable_path_is_not_revealed(self, client):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/hidden/", title="Hidden rule")
        response = _get(client, "/hidden/")
        assert response.status_code == 404
        assert "Hidden" not in response.content.decode()


@pytest.mark.usefixtures("urls")
class TestViewHook:
    def test_hook_object_is_used(self, client, seen):
        Page.objects.create(title="Public page", slug="pub", description="Desc")
        response = _get(client, "/pages/pub/")
        assert response.status_code == 200
        data = response.json()
        assert data["partial"] is False
        assert data["version"] == 1
        assert data["title"] == "View title"  # the view layer applies, as on the page
        assert data["description"] == "Desc"
        assert data["canonical"] == "https://testserver/pages/pub/"
        assert "dispatch" not in seen
        assert seen["setup_kwargs"] == {"slug": "pub"}
        assert seen["path"] == "/pages/pub/"
        assert response["Cache-Control"] == "public, max-age=0"
        assert response["X-Robots-Tag"] == "noindex"

    def test_hook_none_is_404(self, client, seen):
        Page.objects.create(title="Draft page", slug="draft", description="secret draft")
        response = _get(client, "/pages/draft/")
        assert response.status_code == 404
        assert "secret" not in response.content.decode()
        assert "dispatch" not in seen

    def test_hook_raising_http404_is_404(self, client):
        assert _get(client, "/posts/missing/").status_code == 404

    def test_schema_profiles_of_the_object(self, client):
        Post.objects.create(title="A post", slug="p", author=Author.objects.create(name="Ann"))
        data = _get(client, "/posts/p/").json()
        assert data["jsonld"][0]["@type"] == "Article"
        assert data["jsonld"][0]["author"] == {"@type": "Person", "name": "Ann"}

    def test_parsed_headers_of_the_caller_do_not_leak(self, rf, seen, urls):
        Page.objects.create(title="Public page", slug="pub")
        request = rf.get("/api/seo/", {"path": "/pages/pub/"}, HTTP_AUTHORIZATION="Bearer t", HTTP_COOKIE="a=b")
        assert request.headers["Authorization"] == "Bearer t"  # parsed and memoised before the copy
        assert request.COOKIES == {"a": "b"}
        headless_urls.SEEN.clear()
        response = headless.SeoMetadataView.as_view()(request)
        assert response.status_code == 200
        assert seen["authorization"] is None
        assert seen["header_authorization"] is None
        assert seen["header_cookie"] is None
        assert seen["cookies"] == {}

    def test_broken_hook_is_404_and_logged(self, client, caplog):
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            response = _get(client, "/broken/x/")
        assert response.status_code == 404
        assert "BrokenDetail" in caplog.text

    def test_positional_url_arguments_reach_the_hook(self, client, seen):
        Page.objects.create(title="Public page", slug="pub")
        assert _get(client, "/positional/pub/").status_code == 200
        assert seen["args"] == ("pub",)

    def test_target_request_is_anonymous(self, client, seen, django_user_model):
        user = django_user_model.objects.create_user("editor", password="pw")
        client.force_login(user)
        session = client.session
        session["preview"] = True
        session.save()
        Page.objects.create(title="Public page", slug="pub")
        _get(client, "/pages/pub/", HTTP_AUTHORIZATION="Bearer token")
        assert seen["user_authenticated"] is False
        assert seen["cookies"] == {}
        assert seen["authorization"] is None
        assert seen["session_keys"] == []

    def test_target_request_is_fresh(self, rf, seen, urls):
        """Nothing of the caller's request reaches the hook: no extra header, no attribute set by middleware."""
        Page.objects.create(title="Public page", slug="pub")
        request = rf.get("/api/seo/", {"path": "/pages/pub/"}, HTTP_X_API_KEY="k", HTTP_HOST="shop.example.com")
        request.tenant = "acme"
        with override_settings(ALLOWED_HOSTS=["shop.example.com"]):
            response = headless.SeoMetadataView.as_view()(request)
        assert response.status_code == 200
        assert seen["api_key"] is None
        assert seen["tenant"] is None
        assert seen["get"] == {}
        assert seen["user_authenticated"] is False  # an anonymous user even without auth middleware
        assert json.loads(response.content)["canonical"] == "https://shop.example.com/pages/pub/"

    def test_protected_subclass_inheriting_the_hook_is_404(self, client, seen):
        Page.objects.create(title="Members page", slug="m")
        assert _get(client, "/members/m/").status_code == 404
        assert seen == {}

    def test_protected_view_can_opt_in(self, client):
        Page.objects.create(title="Members page", slug="m")
        assert _get(client, "/members-public/m/").status_code == 200

    def test_decorated_view_is_404(self, client, seen):
        Page.objects.create(title="Members page", slug="m")
        assert _get(client, "/decorated/m/").status_code == 404
        assert seen == {}

    def test_url_decorator_wins_over_the_class_opt_in(self, client, seen):
        Page.objects.create(title="Members page", slug="m")
        assert _get(client, "/decorated-optin/m/").status_code == 404
        assert seen == {}

    def test_dispatch_decorator_needs_the_opt_in(self, client):
        Page.objects.create(title="Public page", slug="pub")
        assert _get(client, "/never-cache/pub/").status_code == 404
        assert _get(client, "/never-cache-optin/pub/").status_code == 200

    def test_async_hook_is_404(self, client, caplog):
        Page.objects.create(title="Public page", slug="pub")
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            assert _get(client, "/async-hook/pub/").status_code == 404
        assert "not async" in caplog.text

    def test_head(self, client):
        Page.objects.create(title="Public page", slug="pub")
        response = client.head("/api/seo/", {"path": "/pages/pub/"})
        assert response.status_code == 200
        assert response["X-Robots-Tag"] == "noindex"

    @override_settings(
        USE_X_FORWARDED_HOST=True,
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
        ALLOWED_HOSTS=["www.example.com", "testserver"],
        SEO_SUITE={**TEST_SETTINGS, "FORCE_HTTPS_CANONICAL": False},
    )
    def test_host_and_scheme_come_from_the_proxy_headers(self, client, seen):
        Page.objects.create(title="Public page", slug="pub")
        data = _get(
            client, "/pages/pub/", HTTP_X_FORWARDED_HOST="www.example.com", HTTP_X_FORWARDED_PROTO="https"
        ).json()
        assert data["canonical"] == "https://www.example.com/pages/pub/"
        assert data["og"]["url"] == "https://www.example.com/pages/pub/"
        assert seen["language_code"] == "en"

    def test_admin_is_404(self, client):
        assert _get(client, "/admin/").status_code == 404  # admin_view wraps every admin URL

    def test_percent_encoded_path_is_decoded_once(self, client, seen):
        Page.objects.create(title="Public page", slug="pub")
        assert _get(client, "/pages/%70ub/").status_code == 200
        assert seen["path"] == "/pages/pub/"

    def test_max_age(self, client):
        Page.objects.create(title="Public page", slug="pub")
        response = client.get("/api/seo-cached/", {"path": "/pages/pub/"})
        assert response["Cache-Control"] == "public, max-age=60"

    def test_guard_applies(self, client):
        Page.objects.create(title="Public page", slug="pub")
        with override_settings(SEO_SUITE={**TEST_SETTINGS, "INDEXING_GUARD": True}):
            data = _get(client, "/pages/pub/").json()
        assert data["robots"] == "noindex, nofollow"
        assert data["noindex"] is True

    @override_settings(SEO_SUITE={**TEST_SETTINGS, "HEADLESS_FIELDS": ["title"]})
    def test_headless_fields_setting(self, client):
        Page.objects.create(title="Public page", slug="pub")
        assert _get(client, "/pages/pub/").json() == {"version": 1, "title": "View title", "partial": False}


@pytest.mark.usefixtures("urls")
class TestViewPartial:
    def test_view_without_hook_is_partial(self, client, seen):
        data = _get(client, "/plain/").json()
        assert data["partial"] is True
        assert data["title"] is None  # the view layer is not used without the hook
        assert data["robots"] == "index, follow"
        assert "dispatch" not in seen

    def test_function_view_is_partial(self, client):
        assert _get(client, "/fbv/").json()["partial"] is True

    def test_partial_answers_can_be_switched_off(self, client):
        assert client.get("/api/seo-strict/", {"path": "/plain/"}).status_code == 404
        Page.objects.create(title="Public page", slug="pub")
        assert client.get("/api/seo-strict/", {"path": "/pages/pub/"}).status_code == 200

    def test_language_does_not_depend_on_the_caller(self, client):
        provider_registry.register(_LanguageProvider(), name="tests.language")
        assert _get(client, "/plain/", HTTP_ACCEPT_LANGUAGE="ru").json()["title"] == "lang=en"
        assert client.get("/api/seo/", {"path": "/plain/", "lang": "th"}).json()["title"] == "lang=th"
        assert client.get("/api/seo/", {"path": "/plain/", "lang": "xx"}).status_code == 400
        # the path prefix wins over the parameter
        assert client.get("/api/seo/", {"path": "/ru/local/", "lang": "th"}).json()["title"] == "lang=ru"

    @needs_seopath
    def test_partial_uses_path_rules(self, client):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/plain/", title="Plain rule")
        SeoPath.objects.create(path="/api/seo/", title="Endpoint rule")
        data = _get(client, "/plain/").json()
        assert data["title"] == "Plain rule"
        assert data["full_title"] == "Plain rule | Example"

    def test_language_from_the_i18n_prefix(self, client):
        provider_registry.register(_LanguageProvider(), name="tests.language")
        assert _get(client, "/ru/local/").json()["title"] == "lang=ru"
        assert _get(client, "/th/local/").json()["title"] == "lang=th"

    def test_script_prefix_is_stripped(self, rf):
        provider_registry.register(_LanguageProvider(), name="tests.language")
        request = rf.get("/api/seo/", {"path": "/app/plain/"}, SCRIPT_NAME="/app")
        request.path = "/app/api/seo/"
        response = headless.SeoMetadataView.as_view(partial=True)(request)
        assert response.status_code == 200
        assert json.loads(response.content)["h1"] == "path=/app/plain/"

    def test_partial_answers_are_off_by_default(self):
        assert headless.SeoMetadataView.partial is False

    @pytest.mark.parametrize("target", ["/private-plain/", "/private-fbv/"])
    def test_partial_needs_the_view_opt_in(self, client, target):
        assert _get(client, target).status_code == 404
        assert client.get("/api/seo-strict/", {"path": target}).status_code == 404

    @needs_seopath
    def test_a_path_rule_does_not_make_a_view_public(self, client):
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/private-plain/", title="Members area")
        response = _get(client, "/private-plain/")
        assert response.status_code == 404
        assert "Members area" not in response.content.decode()


_LOGIN_REQUIRED = "django.contrib.auth.middleware.LoginRequiredMiddleware"


def _with_login_required_middleware():
    from django.conf import settings

    return override_settings(MIDDLEWARE=[*settings.MIDDLEWARE, _LOGIN_REQUIRED])


needs_login_required_middleware = pytest.mark.skipif(
    not apps.is_installed("django.contrib.auth") or django.VERSION < (5, 1),
    reason="LoginRequiredMiddleware needs Django 5.1+ and django.contrib.auth",
)


@pytest.mark.usefixtures("urls")
@needs_login_required_middleware
class TestLoginRequiredMiddleware:
    """With LoginRequiredMiddleware every view is private unless marked login_not_required."""

    def _get(self, client, target):
        return client.get("/api/seo-open/", {"path": target})

    def test_hook_view_is_404(self, client, seen):
        Page.objects.create(title="Public page", slug="pub")
        with _with_login_required_middleware():
            assert self._get(client, "/pages/pub/").status_code == 404
        assert seen == {}

    def test_opt_in_does_not_override_the_middleware(self, client):
        Page.objects.create(title="Members page", slug="m")
        with _with_login_required_middleware():
            assert self._get(client, "/members-public/m/").status_code == 404
            assert self._get(client, "/plain/").status_code == 404
            assert self._get(client, "/fbv/").status_code == 404

    def test_login_not_required_views_answer(self, client):
        Page.objects.create(title="Public page", slug="pub")
        with _with_login_required_middleware():
            response = self._get(client, "/open/pub/")
            assert response.status_code == 200
            assert response.json()["partial"] is False
            assert self._get(client, "/open-fbv/").json()["partial"] is True

    def test_without_the_middleware_the_same_views_answer(self, client):
        Page.objects.create(title="Public page", slug="pub")
        assert self._get(client, "/pages/pub/").status_code == 200


@pytest.mark.usefixtures("urls")
class TestVary:
    """Absolute URLs come from the host headers, so a shared cache must key on them."""

    def test_vary_on_host_only_by_default(self, client):
        Page.objects.create(title="Public page", slug="pub")
        response = _get(client, "/pages/pub/", HTTP_X_FORWARDED_HOST="evil.example")
        assert response["Vary"] == "Host"
        assert "evil.example" not in response.content.decode()

    @override_settings(
        USE_X_FORWARDED_HOST=True,
        USE_X_FORWARDED_PORT=True,
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
    )
    def test_vary_on_each_forwarded_header_django_reads(self, client):
        Page.objects.create(title="Public page", slug="pub")
        response = _get(client, "/pages/pub/")
        assert [part.strip() for part in response["Vary"].split(",")] == [
            "Host",
            "X-Forwarded-Host",
            "X-Forwarded-Port",
            "X-Forwarded-Proto",
        ]

    @override_settings(
        ALLOWED_HOSTS=["a.example.com", "b.example.com"],
        SEO_SUITE={**TEST_SETTINGS, "FORCE_HTTPS_CANONICAL": False},
    )
    def test_two_hosts_get_their_own_urls(self, client):
        Page.objects.create(title="Public page", slug="pub")
        first = _get(client, "/pages/pub/", HTTP_HOST="a.example.com").json()
        second = _get(client, "/pages/pub/", HTTP_HOST="b.example.com").json()
        assert first["canonical"] == "http://a.example.com/pages/pub/"
        assert second["canonical"] == "http://b.example.com/pages/pub/"

    def test_errors_are_not_cacheable_as_public(self, client):
        response = _get(client, "/nowhere/")
        assert response.status_code == 404
        assert "public" not in response.get("Cache-Control", "")


@pytest.mark.usefixtures("urls")
class TestViewRequestCost:
    """Queries of each answer; the feature adds none to other pages."""

    def test_partial(self, client, django_assert_num_queries):
        _get(client, "/plain/")  # warm the site cache in the sites variant
        with django_assert_num_queries(PATH_RULE_QUERIES):
            assert _get(client, "/plain/").status_code == 200

    def test_hook(self, client, django_assert_num_queries):
        Page.objects.create(title="Public page", slug="pub")
        _get(client, "/pages/pub/")
        # the hook's query, plus the path rule lookup
        with django_assert_num_queries(1 + PATH_RULE_QUERIES):
            assert _get(client, "/pages/pub/").status_code == 200

    def test_hook_declines(self, client, django_assert_num_queries):
        _get(client, "/pages/none/")
        with django_assert_num_queries(1):
            assert _get(client, "/pages/none/").status_code == 404

    def test_other_pages_are_unchanged(self, client, django_assert_num_queries):
        with django_assert_num_queries(0):
            assert client.get("/fbv/").status_code == 200
