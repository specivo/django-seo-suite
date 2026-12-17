"""Site-verification meta tags: rendering, per-site entries, validation, check, request cost."""

import logging

import pytest
from django.core import checks
from django.db import connection
from django.http import HttpResponse, HttpResponseNotFound
from django.template import Context, RequestContext, Template
from django.test import Client, RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import path
from django.views.generic import TemplateView

from seo_suite import checks as seo_checks
from seo_suite import extension, verification
from seo_suite.providers.view_mixin import SeoViewMixin
from seo_suite.verification import VERIFICATION_PROVIDERS, build_table, name_problem, verification_tags

pytestmark = pytest.mark.django_db

rf = RequestFactory()

HEAD = "{% load seo_suite %}{% seo_head %}"
GRANULAR = "{% load seo_suite %}{% seo_verification %}"

GOOGLE = "aBc-123_XyZ"
BING = "0123456789ABCDEF0123456789ABCDEF"


def _conf(verification_setting, **extra):
    return {"VERIFICATION": verification_setting, **extra}


def render(tpl, context=None):
    return Template(tpl).render(Context(context or {}))


def site_two(request):
    return 2


def broken_site(request):
    raise RuntimeError("site lookup failed")


SITE_CALLS = []


def querying_site(request):
    # A tenant lookup by host, as a multi-tenant SITE_ID_RESOLVER does.
    from seo_suite.models import RobotsTxt

    SITE_CALLS.append(request)
    RobotsTxt.objects.exists()
    return 2


# ---- a small URLconf for the full-stack tests (ROOT_URLCONF = this module) --------

PAGE = "<html><head>" + HEAD + "</head><body>page</body></html>"


class MixinPage(SeoViewMixin, TemplateView):
    seo_title = "Mixin page"

    def render_to_response(self, context, **response_kwargs):
        return HttpResponse(Template(PAGE).render(RequestContext(self.request, context)))


def plain_page(request):
    return HttpResponse("plain")


def not_found_page(request, exception=None):
    return HttpResponseNotFound(Template(PAGE).render(RequestContext(request, {})))


handler404 = not_found_page

urlpatterns = [
    path("mixin/", MixinPage.as_view()),
    path("plain/", plain_page),
]


@pytest.fixture
def full_stack(settings):
    settings.ROOT_URLCONF = __name__


def _meta(name, content):
    return f'<meta name="{name}" content="{content}">'


# ---- rendering -----------------------------------------------------------------------


class TestRendering:
    @pytest.mark.parametrize("key", sorted(VERIFICATION_PROVIDERS))
    def test_each_provider_renders_its_tag(self, key):
        with override_settings(SEO_SUITE=_conf({None: {key: "token-1"}})):
            out = render(GRANULAR)
        assert out == _meta(VERIFICATION_PROVIDERS[key], "token-1") + "\n"

    def test_meta_names(self):
        # Names confirmed on each provider's own documentation (see verification.py).
        assert VERIFICATION_PROVIDERS == {
            "google": "google-site-verification",
            "bing": "msvalidate.01",
            "yandex": "yandex-verification",
        }

    def test_list_value_gives_several_tags_in_order(self):
        with override_settings(SEO_SUITE=_conf({None: {"google": ["tokenA", "tokenB", "tokenA"]}})):
            out = render(GRANULAR)
        assert (
            out
            == _meta("google-site-verification", "tokenA") + "\n" + _meta("google-site-verification", "tokenB") + "\n"
        )

    def test_other_pairs(self):
        conf = {None: {"other": [("p:domain_verify", "abc"), ["naver-site-verification", "def"]]}}
        with override_settings(SEO_SUITE=_conf(conf)):
            out = render(GRANULAR)
        assert _meta("p:domain_verify", "abc") in out
        assert _meta("naver-site-verification", "def") in out

    def test_no_setting_renders_nothing(self):
        assert render(GRANULAR) == ""
        assert verification_tags() == ()

    def test_site_entry_replaces_the_fallback_entry(self):
        conf = _conf(
            {None: {"google": GOOGLE, "bing": BING}, 2: {"yandex": "y1"}},
            SITE_ID_RESOLVER=f"{__name__}.site_two",
        )
        with override_settings(SEO_SUITE=conf):
            out = render(GRANULAR, {"request": rf.get("/")})
        assert out == _meta("yandex-verification", "y1") + "\n"

    def test_empty_site_entry_hides_the_fallback(self):
        conf = _conf({None: {"google": GOOGLE}, 2: {}}, SITE_ID_RESOLVER=f"{__name__}.site_two")
        with override_settings(SEO_SUITE=conf):
            assert render(GRANULAR, {"request": rf.get("/")}) == ""

    def test_other_site_uses_the_fallback(self):
        conf = _conf({None: {"google": GOOGLE}, 3: {"bing": BING}}, SITE_ID_RESOLVER=f"{__name__}.site_two")
        with override_settings(SEO_SUITE=conf):
            out = render(GRANULAR, {"request": rf.get("/")})
        assert out == _meta("google-site-verification", GOOGLE) + "\n"

    def test_no_entry_for_the_site_and_no_fallback_renders_nothing(self):
        conf = _conf({3: {"google": GOOGLE}}, SITE_ID_RESOLVER=f"{__name__}.site_two")
        with override_settings(SEO_SUITE=conf):
            assert render(GRANULAR, {"request": rf.get("/")}) == ""

    def test_tuple_values(self):
        conf = {None: {"google": ("a1", "b2"), "other": (("p:domain_verify", "x"),)}}
        with override_settings(SEO_SUITE=_conf(conf)):
            out = render(GRANULAR)
        assert out.count("google-site-verification") == 2
        assert _meta("p:domain_verify", "x") in out

    def test_head_resolving_lazily_looks_the_site_up_once(self):
        # ``seo`` unset, request present: seo_head resolves; the tags reuse its site id.
        SITE_CALLS.clear()
        conf = _conf({None: {"google": GOOGLE}, 2: {"bing": BING}}, SITE_ID_RESOLVER=f"{__name__}.querying_site")
        with override_settings(SEO_SUITE=conf):
            out = render(HEAD, {"request": rf.get("/")})
        assert _meta("msvalidate.01", BING) in out
        assert len(SITE_CALLS) == 1

    def test_tags_render_when_seo_is_none(self):
        # No ``seo`` and no request: nothing is resolved, the tags still render.
        with override_settings(SEO_SUITE=_conf({None: {"google": GOOGLE}})):
            out = render(HEAD, {"seo": None})
        # Extension renderers (the extension test variant) may add fragments after the tags.
        assert out.startswith(_meta("google-site-verification", GOOGLE) + "\n")

    def test_granular_tag_renders_the_same_as_the_head(self):
        conf = _conf({None: {"google": [GOOGLE, "second"], "bing": BING, "other": [("p:domain_verify", "x")]}})
        with override_settings(SEO_SUITE=conf):
            head = render(HEAD, {"seo": None})
            granular = render(GRANULAR)
        assert granular and head.startswith(granular)

    def test_tags_render_with_the_indexing_guard_on(self, full_stack):
        conf = _conf({None: {"google": GOOGLE}}, INDEXING_GUARD=True)
        with override_settings(SEO_SUITE=conf):
            body = Client().get("/mixin/").content.decode()
        assert '<meta name="robots" content="noindex, nofollow">' in body
        assert _meta("google-site-verification", GOOGLE) in body

    def test_public_helper_is_exported(self):
        assert extension.verification_tags is verification_tags
        assert "verification_tags" in extension.__all__


# ---- validation and escaping ------------------------------------------------------------


class TestValues:
    @pytest.mark.parametrize(
        "value",
        ['abc"def', "abc<script>", "a b", "abc\n", "", "x" * 257, '<meta name="google-site-verification" content="x">'],
    )
    def test_bad_value_is_skipped_with_one_log_record(self, value, caplog):
        conf = _conf({None: {"google": [value, "good"]}})
        with override_settings(SEO_SUITE=conf), caplog.at_level(logging.WARNING, logger="seo_suite"):
            first = render(GRANULAR)
            second = render(GRANULAR)
        assert first == second == _meta("google-site-verification", "good") + "\n"
        records = [r for r in caplog.records if "VERIFICATION" in r.getMessage()]
        assert len(records) == 1
        assert "<script>" not in first

    def test_longest_value_and_all_allowed_characters(self):
        long_value = "a" * 256
        mixed = "Az09_.:=+/-"
        with override_settings(SEO_SUITE=_conf({None: {"google": [long_value, mixed]}})):
            out = render(GRANULAR)
        assert _meta("google-site-verification", long_value) in out
        assert _meta("google-site-verification", mixed) in out

    def test_non_string_value_is_skipped(self):
        table = build_table({None: {"google": [123, None]}})
        assert table.entries == {None: ()}
        assert len(table.problems) == 2

    def test_autoescape_still_applies(self):
        # Belt and braces: even a value that slipped past validation is escaped.
        out = Template("{% include 'seo_suite/_verification.html' %}").render(
            Context({"verification_tags": [("x", '"><script>')]})
        )
        assert "<script>" not in out
        assert "&quot;&gt;&lt;script&gt;" in out


class TestOtherNames:
    @pytest.mark.parametrize(
        "name",
        [
            "norton-safeweb-site-verification",
            "p:domain_verify",
            "facebook-domain-verification",
            "baidu-site-verification",
            "naver-site-verification",
            "google-adsense-account",
            "Seznam-WMT",
            "a",
        ],
    )
    def test_valid(self, name):
        assert name_problem(name) is None

    @pytest.mark.parametrize(
        "name",
        [
            "googlebot-image",
            "Googlebot-Video",
            "AdsBot-Google",
            "Mediapartners-Google",
            "Storebot-Google",
            "GoogleOther",
            "YandexImages",
            "bingbot",
            "apple-itunes-app",
            "apple-mobile-web-app-title",
            "msapplication-TileColor",
            "csrf-token",
            "turbo-visit-control",
            "citation_title",
            "dc.title",
            "pinterest",
            "Keywords",
        ],
    )
    def test_crawler_and_behaviour_names_are_refused(self, name):
        assert "standard meta name" in name_problem(name)

    @pytest.mark.parametrize("name", ["robot\u017f", "descr\u0131ption", "descr\u0130ption", "\u212aeywords"])
    def test_non_ascii_look_alikes_are_refused(self, name):
        # Unicode case folding would read these as robots / description / keywords.
        assert "must be 1-64 characters" in name_problem(name)

    @pytest.mark.parametrize(
        "name",
        ["robots", "ROBOTS", "description", "viewport", "googlebot", "GPTBot", "og:title", "twitter:card"],
    )
    def test_reserved_names_are_refused(self, name):
        assert "standard meta name" in name_problem(name)

    @pytest.mark.parametrize("name", ["og:verified", "twitter:validated", "apple-domain-verification"])
    def test_verification_marker_does_not_open_reserved_prefixes(self, name):
        assert "standard meta name" in name_problem(name)

    def test_allowlisted_name_points_to_its_key(self):
        assert "use 'google'" in name_problem("google-site-verification")

    @pytest.mark.parametrize("name", ["", "-lead", "has space", 'quo"te', "a<b", "x" * 65, "ünï", None, 5])
    def test_bad_characters_are_refused(self, name):
        assert "must be 1-64 characters" in name_problem(name)

    def test_refused_names_are_not_rendered(self):
        conf = {None: {"other": [("robots", "noindex"), ("ok-verification", "v")]}}
        with override_settings(SEO_SUITE=_conf(conf)):
            out = render(GRANULAR)
        assert out == _meta("ok-verification", "v") + "\n"


# ---- E034 ---------------------------------------------------------------------------------


def _e034(setting):
    with override_settings(SEO_SUITE=_conf(setting)):
        messages = seo_checks.check_verification()
    assert all(message.id == "seo_suite.E034" for message in messages)
    return messages


class TestCheck:
    def test_valid_setting_has_no_message(self):
        assert _e034({None: {"google": [GOOGLE], "bing": BING, "other": [("p:domain_verify", "x")]}, 2: {}}) == []

    def test_default_has_no_message(self):
        assert seo_checks.check_verification() == []

    def test_token_length_cap_is_256(self):
        assert _e034({None: {"google": "a" * 256}}) == []
        messages = _e034({None: {"google": "a" * 257}})
        assert len(messages) == 1
        assert "must be 1-256 characters" in messages[0].msg

    @pytest.mark.parametrize(
        "setting, fragment",
        [
            ({None: {"gogle": "x"}}, "unknown provider key 'gogle'"),
            ({None: {"pinterest": "x"}}, "unknown provider key 'pinterest'"),
            ({None: {"google": 'a"b'}}, "value 'a\"b' must be"),
            ({None: {"google": {"x": 1}}}, "must be a string or a list of strings"),
            ({None: {"other": [("robots", "noindex")]}}, "standard meta name"),
            ({None: {"other": [("bad name", "x")]}}, "must be 1-64 characters"),
            ({None: {"other": [("one", "two", "three")]}}, "is not a (name, value) pair"),
            ({None: {"other": "x"}}, "must be a list of (name, value) pairs"),
            ({None: "google"}, "must be a dict of provider keys"),
            ({"2": {"google": "x"}}, "must be a site id"),
            ({True: {"google": "x"}}, "must be a site id"),
            (["google", "x"], "must be a dict keyed by site id"),
        ],
    )
    def test_problems(self, setting, fragment):
        messages = _e034(setting)
        assert len(messages) == 1
        assert fragment in messages[0].msg
        assert "not the whole <meta> tag" in messages[0].hint

    def test_one_message_per_problem(self):
        messages = _e034({None: {"google": ["a b", "c<d"], "gogle": "x"}, "2": {}})
        assert len(messages) == 4

    def test_registered_and_run_under_the_tag(self):
        assert seo_checks.check_verification in seo_checks.ALL_CHECKS
        with override_settings(SEO_SUITE=_conf({None: {"google": "<x>"}})):
            ids = [m.id for m in checks.run_checks(tags=[seo_checks.TAG])]
        assert "seo_suite.E034" in ids


# ---- caching and failure isolation -----------------------------------------------------------


class TestCaching:
    def test_table_is_built_once_per_settings_load(self, monkeypatch):
        built = []
        real = verification.build_table
        monkeypatch.setattr(verification, "build_table", lambda raw: built.append(raw) or real(raw))
        with override_settings(SEO_SUITE=_conf({None: {"google": "one"}})):
            render(GRANULAR)
            render(GRANULAR)
            assert len(built) == 1
        with override_settings(SEO_SUITE=_conf({None: {"google": "two"}})):
            assert render(GRANULAR) == _meta("google-site-verification", "two") + "\n"
        assert len(built) == 2

    def test_no_site_lookup_without_per_site_entries(self, monkeypatch):
        monkeypatch.setattr(verification, "_site_id", lambda request: pytest.fail("site looked up"))
        with override_settings(SEO_SUITE=_conf({None: {"google": GOOGLE}})):
            assert render(GRANULAR, {"request": rf.get("/")})


class TestFailureIsolation:
    def test_broken_site_resolver_renders_nothing_and_logs(self, caplog):
        # Fail closed: the fallback entry may belong to another site's owner.
        conf = _conf({None: {"google": GOOGLE}, 2: {"bing": BING}}, SITE_ID_RESOLVER=f"{__name__}.broken_site")
        with override_settings(SEO_SUITE=conf), caplog.at_level(logging.ERROR, logger="seo_suite"):
            out = render(GRANULAR, {"request": rf.get("/")})
        assert out == ""
        assert any("Could not resolve the site" in r.getMessage() for r in caplog.records)

    def test_broken_resolver_without_per_site_entries_is_not_called(self):
        conf = _conf({None: {"google": GOOGLE}}, SITE_ID_RESOLVER=f"{__name__}.broken_site")
        with override_settings(SEO_SUITE=conf):
            assert render(GRANULAR, {"request": rf.get("/")}) == _meta("google-site-verification", GOOGLE) + "\n"

    def test_unreadable_setting_is_cached_and_logged_once(self, monkeypatch, caplog):
        calls = []

        def broken(raw):
            calls.append(raw)
            raise RuntimeError("odd mapping")

        monkeypatch.setattr(verification, "build_table", broken)
        with override_settings(SEO_SUITE=_conf({None: {"google": GOOGLE}})), caplog.at_level(logging.WARNING):
            assert render(GRANULAR) == render(GRANULAR) == ""
            messages = seo_checks.check_verification()
        assert len(calls) == 2  # once for the table (cached), once for the check
        assert [m.id for m in messages] == ["seo_suite.E034"]
        assert "cannot be read" in messages[0].msg
        assert len([r for r in caplog.records if "VERIFICATION" in r.getMessage()]) == 1

    def test_an_error_while_building_does_not_break_the_page(self, monkeypatch, caplog, full_stack):
        def boom(request=None):
            raise RuntimeError("boom")

        monkeypatch.setattr(verification, "verification_tags", boom)
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            response = Client().get("/mixin/")
        assert response.status_code == 200
        assert "<title>Mixin page" in response.content.decode()
        assert any("site-verification tags failed" in r.getMessage() for r in caplog.records)


# ---- request cost -------------------------------------------------------------------------------

ON = _conf({None: {"google": GOOGLE, "bing": BING}})
PER_SITE = _conf({None: {"google": GOOGLE}, 2: {"bing": BING}}, SITE_ID_RESOLVER=f"{__name__}.site_two")


def _count(url, conf):
    with override_settings(SEO_SUITE=conf), CaptureQueriesContext(connection) as ctx:
        response = Client().get(url)
    return response, len(ctx.captured_queries)


QUERYING = _conf({None: {"google": GOOGLE}, 2: {"bing": BING}}, SITE_ID_RESOLVER=f"{__name__}.querying_site")


class TestRequestCost:
    @pytest.mark.parametrize("conf", [{}, ON], ids=["off", "on"])
    def test_plain_200_adds_no_queries(self, conf, full_stack, django_assert_num_queries):
        with override_settings(SEO_SUITE=conf), django_assert_num_queries(0):
            assert Client().get("/plain/").status_code == 200

    @pytest.mark.parametrize("url, status", [("/mixin/", 200), ("/missing/", 404)])
    @pytest.mark.parametrize("conf", [ON, PER_SITE, QUERYING], ids=["fallback", "per-site", "querying-resolver"])
    def test_seo_page_costs_the_same_with_tags(self, url, status, conf, full_stack):
        Client().get(url)  # warm per-process caches (the sites framework caches the Site)
        off, queries_off = _count(url, {key: value for key, value in conf.items() if key != "VERIFICATION"})
        on, queries_on = _count(url, conf)
        assert (off.status_code, on.status_code) == (status, status)
        assert "-verification" in on.content.decode() or "msvalidate.01" in on.content.decode()
        assert queries_on == queries_off

    @pytest.mark.parametrize("url, status", [("/mixin/", 200), ("/missing/", 404)])
    def test_sites_framework_without_a_resolver(self, url, status, full_stack):
        from django.apps import apps

        if not apps.is_installed("django.contrib.sites"):
            pytest.skip("needs django.contrib.sites (SEO_SUITE_TEST_SITES=1)")
        conf = _conf({None: {"google": GOOGLE}, 1: {"bing": BING}})
        Client().get(url)
        off, queries_off = _count(url, {})
        on, queries_on = _count(url, conf)
        assert (off.status_code, on.status_code) == (status, status)
        assert _meta("msvalidate.01", BING) in on.content.decode()
        assert queries_on == queries_off
