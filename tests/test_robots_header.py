"""X-Robots-Tag: header values, the middleware steps, the view decorator and checks E032/W034."""

import asyncio
import io
import logging

import pytest
from django.db import connection
from django.http import FileResponse, HttpResponse, JsonResponse, StreamingHttpResponse
from django.template import RequestContext, Template
from django.test import AsyncClient, Client, RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import path
from django.views import View

from seo_suite import checks as seo_checks
from seo_suite import extension
from seo_suite import robots_header as rh
from seo_suite.context import _CACHE_ATTR
from seo_suite.decorators import set_robots_header, x_robots_tag
from seo_suite.guard import GUARD_ROBOTS
from seo_suite.metadata import SeoMetadata
from seo_suite.middleware import RobotsTagMiddleware
from seo_suite.robots import RobotsDirectives

pytestmark = pytest.mark.django_db

rf = RequestFactory()
H = "X-Robots-Tag"

PDF_RULE = {"pattern": r"^/downloads/", "robots": "noindex", "content_types": ["application/pdf"]}
FILES_RULE = {"pattern": r"^/files/", "robots": "noindex, nofollow"}
FROM_METADATA = {"ROBOTS_HEADER_FROM_METADATA": True}

# ---- a small URLconf for the full-stack tests (ROOT_URLCONF = this module) --------

HEAD = "{% load seo_suite %}<html><head>{% seo_head %}</head><body>page</body></html>"


def seo_page(request, robots="noindex, follow"):
    request.seo_suite_test_robots = robots
    return HttpResponse(Template(HEAD).render(RequestContext(request, {})))


def plain_page(request):
    return HttpResponse("plain")


async def async_file(request):
    return HttpResponse(b"%PDF-1.4", content_type="application/pdf")


@x_robots_tag("noindex, noimageindex")
async def async_decorated(request):
    return HttpResponse("x")


urlpatterns = [
    path("seo/", seo_page),
    path("index/", seo_page, {"robots": "index, follow"}),
    path("plain/", plain_page),
    path("downloads/a.pdf", async_file),
    path("decorated/", async_decorated),
]


@pytest.fixture
def full_stack(settings):
    settings.ROOT_URLCONF = __name__
    settings.SEO_SUITE = {
        **settings.SEO_SUITE,
        "RESOLVER_CLASS": "tests.test_robots_header.RequestRobotsResolver",
    }


def _resolver_class():
    from seo_suite.resolver import Resolver

    class RequestRobotsResolver(Resolver):
        """Takes the robots value from the request, so a URL decides what the page says."""

        def get_view_layer(self, context):
            robots = getattr(context.request, "seo_suite_test_robots", None)
            return SeoMetadata.partial(robots=robots) if robots else None

    return RequestRobotsResolver


RequestRobotsResolver = _resolver_class()


def _run(response, request=None, **conf):
    """``response`` through the middleware with ``SEO_SUITE = conf``."""
    request = request or rf.get("/")
    with override_settings(SEO_SUITE=conf):
        return RobotsTagMiddleware(lambda _request: response)(request)


def _attached(request, robots):
    setattr(request, _CACHE_ATTR, SeoMetadata.partial(robots=robots).finalize())
    return request


# ---- header values ------------------------------------------------------------------


class TestHeaderValue:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("noindex", "noindex"),
            ("NoIndex ,follow", "noindex, follow"),
            ("none", "noindex, nofollow"),
            ({"index": False, "max_snippet": 20}, "noindex, max-snippet:20"),
            (RobotsDirectives(index=False, noimageindex=True), "noindex, noimageindex"),
            ("googlebot: noindex, nofollow", "googlebot: noindex, nofollow"),
            ("googlebot:NOINDEX, otherbot: nofollow", "googlebot: noindex, otherbot: nofollow"),
            ("unavailable_after: 2030-01-01", "unavailable_after: 2030-01-01T00:00:00+00:00"),
        ],
    )
    def test_valid(self, value, expected):
        assert rh.header_value(value) == expected

    @pytest.mark.parametrize(
        "value",
        [
            "",
            {},
            RobotsDirectives(),
            "noindex\r\nSet-Cookie: a=b",
            "noindex,\r\nx",
            "noindex\n",
            "noindex\x00",
            {"extras": ["x\r\ny"]},
            "noindex, ünïcode",
            "max-snippet:abc",
            "googlé: noindex",
            "googlebot: otherbot: noindex",
            "x" * (rh.MAX_LENGTH + 1),
        ],
    )
    def test_invalid_raises_value_error(self, value):
        with pytest.raises(ValueError):
            rh.header_value(value)

    @pytest.mark.parametrize(
        "value",
        [
            {"noindex": True, "googlebot": "nofollow"},
            {"nofollow": True, "max_foo": 3},
            RobotsDirectives(index=False, extras=("foo:bar", "noarchive")),
        ],
    )
    def test_crawler_prefix_hidden_in_structured_value_is_refused(self, value):
        with pytest.raises(ValueError, match="crawler prefix"):
            rh.header_value(value)

    def test_control_characters_in_lazy_and_other_objects_are_refused(self):
        from django.utils.functional import lazy

        class Text:
            def __str__(self):
                return "nofollow\r\nX: y"

        lazy_text = lazy(lambda: "noarchive\r\nSet-Cookie: a=b", str)()
        for value in ({"noindex": True, "extras": [lazy_text]}, {"noindex": True, "extras": [Text()]}, lazy_text):
            with pytest.raises(ValueError, match="control"):
                rh.header_value(value)

    @pytest.mark.parametrize("value", [5, ["noindex"], object()])
    def test_wrong_type_raises_type_error(self, value):
        with pytest.raises(TypeError):
            rh.header_value(value)

    def test_none_is_empty(self):
        with pytest.raises(ValueError, match="at least one directive"):
            rh.header_value(None)

    @pytest.mark.parametrize("value", ["noidex", "noindex, nofolow", "googlebot: noidex", {"extras": ["custom"]}])
    def test_unknown_directive_is_refused(self, value):
        with pytest.raises(ValueError, match="Unknown"):
            rh.header_value(value)

    def test_ineffective_directive_is_accepted(self):
        assert rh.header_value("noindex, noarchive") == "noindex, noarchive"

    def test_scoped_value_with_rfc850_date(self):
        value = "googlebot: unavailable_after: Friday, 25-Jun-10 15:00:00 GMT"
        assert rh.header_value(value) == "googlebot: unavailable_after: 2010-06-25T15:00:00+00:00"


class TestMetadataHeaderValue:
    @pytest.mark.parametrize("robots", [None, "", "index, follow", "index", "follow", "all", "index, follow, x:y"])
    def test_nothing_new_gives_no_header(self, robots):
        assert rh.metadata_header_value(robots) is None

    @pytest.mark.parametrize(
        ("robots", "expected"),
        [
            ("noindex, follow", "noindex, follow"),
            ("index, follow, max-image-preview:large", "index, follow, max-image-preview:large"),
            ("noindex, googlebot:nofollow", "noindex"),  # a crawler prefix means something else in a header
            ("noindex, noarchive", "noindex, noarchive"),
        ],
    )
    def test_value(self, robots, expected):
        assert rh.metadata_header_value(robots) == expected

    def test_non_string_value(self):
        assert rh.metadata_header_value({"index": False}) == "noindex"

    def test_unreadable_value_is_logged_not_raised(self, caplog):
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            assert rh.metadata_header_value(object()) is None
        assert "X-Robots-Tag" in caplog.text


# ---- the middleware, step by step -----------------------------------------------------


class TestSteps:
    def test_nothing_configured_adds_nothing(self):
        assert H not in _run(HttpResponse("x"))

    def test_guard_wins_over_rules(self):
        response = _run(HttpResponse("x"), rf.get("/files/a"), INDEXING_GUARD=True, ROBOTS_HEADER_RULES=[FILES_RULE])
        assert response[H] == GUARD_ROBOTS

    def test_guard_combines_with_a_decorator_value(self):
        view = x_robots_tag("noarchive")(lambda request: HttpResponse("x"))
        with override_settings(SEO_SUITE={"INDEXING_GUARD": True}):
            response = RobotsTagMiddleware(view)(rf.get("/"))
        assert response[H] == "noindex, nofollow, noarchive"

    def test_app_set_header_is_kept(self):
        app = HttpResponse("x")
        app[H] = "noarchive"
        assert _run(app, rf.get("/files/a"), ROBOTS_HEADER_RULES=[FILES_RULE])[H] == "noarchive"

    @pytest.mark.parametrize("status", [301, 302, 304, 404, 410, 500])
    def test_non_2xx_is_skipped(self, status):
        response = _run(HttpResponse("x", status=status), rf.get("/files/a"), ROBOTS_HEADER_RULES=[FILES_RULE])
        assert H not in response

    @pytest.mark.parametrize("status", [200, 201, 204, 206])
    def test_2xx_gets_the_rule(self, status):
        response = _run(HttpResponse("x", status=status), rf.get("/files/a"), ROBOTS_HEADER_RULES=[FILES_RULE])
        assert response[H] == "noindex, nofollow"

    def test_first_matching_rule_wins(self):
        rules = [{"pattern": r"^/files/public/", "robots": "noarchive"}, FILES_RULE]
        assert _run(HttpResponse("x"), rf.get("/files/public/a"), ROBOTS_HEADER_RULES=rules)[H] == "noarchive"
        assert _run(HttpResponse("x"), rf.get("/files/other"), ROBOTS_HEADER_RULES=rules)[H] == "noindex, nofollow"

    def test_unmatched_path_gets_nothing(self):
        assert H not in _run(HttpResponse("x"), rf.get("/about/"), ROBOTS_HEADER_RULES=[FILES_RULE])

    def test_pattern_is_searched_not_anchored(self):
        rule = {"pattern": r"\.pdf$", "robots": "noindex"}
        assert _run(HttpResponse("x"), rf.get("/a/b/c.pdf"), ROBOTS_HEADER_RULES=[rule])[H] == "noindex"

    def test_pattern_matches_path_info_without_script_prefix(self):
        request = rf.get("/files/a")
        request.path = "/prefix/files/a"  # path_info stays "/files/a"
        assert _run(HttpResponse("x"), request, ROBOTS_HEADER_RULES=[{**FILES_RULE, "pattern": r"^/files/"}])[H]

    def test_content_types_narrow(self):
        pdf = HttpResponse(b"%PDF", content_type="application/pdf")
        html = HttpResponse("x", content_type="text/html; charset=utf-8")
        assert _run(pdf, rf.get("/downloads/a.pdf"), ROBOTS_HEADER_RULES=[PDF_RULE])[H] == "noindex"
        assert H not in _run(html, rf.get("/downloads/"), ROBOTS_HEADER_RULES=[PDF_RULE])

    def test_content_type_parameters_and_case_are_ignored(self):
        response = HttpResponse(b"%PDF", content_type="Application/PDF; name=a.pdf")
        assert _run(response, rf.get("/downloads/a.pdf"), ROBOTS_HEADER_RULES=[PDF_RULE])[H] == "noindex"

    def test_content_type_wildcard(self):
        rule = {"pattern": r"^/media/", "robots": "noimageindex", "content_types": ["image/*"]}
        png = HttpResponse(b"", content_type="image/png")
        text = HttpResponse(b"", content_type="text/plain")
        assert _run(png, rf.get("/media/a.png"), ROBOTS_HEADER_RULES=[rule])[H] == "noimageindex"
        assert H not in _run(text, rf.get("/media/a.txt"), ROBOTS_HEADER_RULES=[rule])

    def test_narrowed_rule_falls_through_to_the_next(self):
        rules = [PDF_RULE, {"pattern": r"^/downloads/", "robots": "noarchive"}]
        assert _run(HttpResponse("x"), rf.get("/downloads/a"), ROBOTS_HEADER_RULES=rules)[H] == "noarchive"

    def test_rule_value_is_normalised(self):
        rule = {"pattern": r"^/", "robots": {"index": False, "follow": False}}
        assert _run(HttpResponse("x"), ROBOTS_HEADER_RULES=[rule])[H] == "noindex, nofollow"

    def test_crawler_scoped_rule_is_kept(self):
        rule = {"pattern": r"^/files/", "robots": "googlebot: noindex"}
        assert _run(HttpResponse("x"), rf.get("/files/a"), ROBOTS_HEADER_RULES=[rule])[H] == "googlebot: noindex"


class TestFilesAndStreams:
    def test_file_response_gets_the_header_and_keeps_its_content(self):
        response = FileResponse(io.BytesIO(b"%PDF-1.4"), filename="a.pdf")
        response = _run(response, rf.get("/downloads/a.pdf"), ROBOTS_HEADER_RULES=[PDF_RULE])
        assert response[H] == "noindex"
        assert b"".join(response.streaming_content) == b"%PDF-1.4"

    def test_streaming_response_is_not_consumed(self):
        consumed = []

        def stream():
            consumed.append(True)
            yield b"chunk"

        iterator = stream()
        response = StreamingHttpResponse(iterator, content_type="application/pdf")
        response = _run(response, rf.get("/downloads/x"), ROBOTS_HEADER_RULES=[PDF_RULE])
        assert response[H] == "noindex"
        assert consumed == []  # the generator has not started
        assert b"".join(response.streaming_content) == b"chunk"

    def test_streaming_html_with_metadata_is_not_consumed(self):
        consumed = []

        def stream():
            consumed.append(True)
            yield b"<html>"

        request = _attached(rf.get("/"), "noindex")
        response = _run(StreamingHttpResponse(stream()), request, **FROM_METADATA)
        assert response[H] == "noindex"
        assert consumed == []


class TestMetadataStep:
    def test_off_by_default(self):
        assert H not in _run(HttpResponse("x"), _attached(rf.get("/"), "noindex"))

    def test_on_with_attached_metadata(self):
        assert _run(HttpResponse("x"), _attached(rf.get("/"), "noindex"), **FROM_METADATA)[H] == "noindex"

    def test_only_the_value_true_switches_it_on(self):
        conf = {"ROBOTS_HEADER_FROM_METADATA": "yes"}
        assert H not in _run(HttpResponse("x"), _attached(rf.get("/"), "noindex"), **conf)

    def test_only_html(self):
        response = JsonResponse({"a": 1})
        assert H not in _run(response, _attached(rf.get("/"), "noindex"), **FROM_METADATA)

    def test_nothing_attached_nothing_resolved(self, monkeypatch):
        from seo_suite import context

        def fail(*args, **kwargs):
            raise AssertionError("the middleware must not resolve")

        monkeypatch.setattr(context, "resolve_seo", fail)
        assert H not in _run(HttpResponse("x"), rf.get("/"), **FROM_METADATA)

    def test_plain_index_follow_gives_no_header(self):
        assert H not in _run(HttpResponse("x"), _attached(rf.get("/"), "index, follow"), **FROM_METADATA)

    def test_rule_wins_over_metadata(self):
        request = _attached(rf.get("/files/a"), "noindex")
        conf = {**FROM_METADATA, "ROBOTS_HEADER_RULES": [{"pattern": "^/files/", "robots": "noarchive"}]}
        assert _run(HttpResponse("x"), request, **conf)[H] == "noarchive"

    def test_non_2xx_skipped(self):
        response = HttpResponse("x", status=404)
        assert H not in _run(response, _attached(rf.get("/"), "noindex"), **FROM_METADATA)


@pytest.mark.usefixtures("full_stack")
class TestFullStack:
    def _get(self, url, **conf):
        from django.conf import settings

        with override_settings(SEO_SUITE={**settings.SEO_SUITE, **conf}):
            return Client().get(url)

    def test_page_that_resolved_metadata(self):
        response = self._get("/seo/", **FROM_METADATA)
        assert '<meta name="robots" content="noindex, follow">' in response.content.decode()
        assert response[H] == "noindex, follow"

    def test_page_with_index_follow(self):
        assert H not in self._get("/index/", **FROM_METADATA)

    def test_setting_off(self):
        assert H not in self._get("/seo/")

    def test_page_that_never_used_seo_gets_nothing_and_runs_no_query(self, django_assert_num_queries):
        from django.conf import settings

        conf = {**settings.SEO_SUITE, **FROM_METADATA, "ROBOTS_HEADER_RULES": [FILES_RULE]}
        with override_settings(SEO_SUITE=conf), django_assert_num_queries(0):
            response = Client().get("/plain/")
        assert response.status_code == 200
        assert H not in response

    @pytest.mark.parametrize("url", ["/plain/", "/seo/", "/missing/"])
    def test_query_count_is_the_same_with_the_feature_on(self, url):
        from django.conf import settings

        off_conf = settings.SEO_SUITE
        on_conf = {**off_conf, **FROM_METADATA, "ROBOTS_HEADER_RULES": [FILES_RULE, PDF_RULE]}
        Client().get(url)  # warm per-process caches
        counts = []
        for conf in (off_conf, on_conf):
            with override_settings(SEO_SUITE=conf), CaptureQueriesContext(connection) as ctx:
                Client().get(url)
            counts.append(len(ctx.captured_queries))
        assert counts[0] == counts[1]

    def test_async_view_through_async_client(self):
        async def get():
            return await AsyncClient().get("/downloads/a.pdf")

        from django.conf import settings

        with override_settings(SEO_SUITE={**settings.SEO_SUITE, "ROBOTS_HEADER_RULES": [PDF_RULE]}):
            response = asyncio.run(get())
        assert response.status_code == 200
        assert response[H] == "noindex"

    def test_async_client_guard_and_metadata(self):
        from django.conf import settings

        async def get(url):
            return await AsyncClient().get(url)

        with override_settings(SEO_SUITE={**settings.SEO_SUITE, "INDEXING_GUARD": True}):
            assert asyncio.run(get("/plain/"))[H] == GUARD_ROBOTS
        with override_settings(SEO_SUITE={**settings.SEO_SUITE, **FROM_METADATA}):
            assert asyncio.run(get("/seo/"))[H] == "noindex, follow"

    def test_async_decorated_view_through_async_client(self):
        async def get():
            return await AsyncClient().get("/decorated/")

        assert asyncio.run(get())[H] == "noindex, noimageindex"


class TestRules:
    def test_compiled_once_per_settings_load(self):
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": [FILES_RULE]}):
            first = rh.get_rules()
            assert rh.get_rules() is first
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": [FILES_RULE, PDF_RULE]}):
            assert len(rh.get_rules()) == 2

    def test_bad_rule_is_skipped_and_logged(self, caplog):
        rules = [{"pattern": "(", "robots": "noindex"}, FILES_RULE]
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            response = _run(HttpResponse("x"), rf.get("/files/a"), ROBOTS_HEADER_RULES=rules)
        assert response[H] == "noindex, nofollow"
        assert "ROBOTS_HEADER_RULES[0]" in caplog.text

    def test_rules_not_a_list_apply_nothing(self, caplog):
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            assert H not in _run(HttpResponse("x"), rf.get("/files/a"), ROBOTS_HEADER_RULES={"a": 1})

    def test_guard_failure_fails_closed(self, monkeypatch, caplog):
        def broken(existing):
            raise RuntimeError("boom")

        monkeypatch.setattr("seo_suite.middleware._combine", broken)
        app = HttpResponse("x")
        app[H] = "noarchive"
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            response = _run(app, INDEXING_GUARD=True)
        assert response[H] == GUARD_ROBOTS
        assert "guard" in caplog.text

    def test_guard_decision_failure_does_not_noindex(self, monkeypatch, caplog):
        def broken(**kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr("seo_suite.middleware.indexing_blocked", broken)
        conf = {"INDEXING_GUARD": True, "INDEXING_GUARD_HOSTS": ["staging.example"]}
        conf["ROBOTS_HEADER_RULES"] = [FILES_RULE]
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            plain = _run(HttpResponse("x"), rf.get("/about/"), **conf)
            ruled = _run(HttpResponse("x"), rf.get("/files/a"), **conf)
        assert H not in plain  # a production host must not be noindexed by an error
        assert ruled[H] == "noindex, nofollow"  # the remaining steps still run
        assert "indexing guard" in caplog.text

    def test_value_with_a_broken_str_is_skipped_once(self, caplog):
        class Broken:
            def __str__(self):
                raise RuntimeError("boom")

        rules = [{"pattern": "^/files/", "robots": {"extras": [Broken()]}}, FILES_RULE]
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": rules}), caplog.at_level(logging.ERROR):
            assert len(rh.get_rules()) == 1
            assert rh.get_rules() is rh.get_rules()
            assert _ids(seo_checks.check_robots_header_settings()) == ["seo_suite.E032"]

    def test_failure_is_logged_and_the_response_kept(self, monkeypatch, caplog):
        def broken():
            raise RuntimeError("boom")

        monkeypatch.setattr("seo_suite.middleware.get_rules", broken)
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            response = _run(HttpResponse("body"), rf.get("/files/a"))
        assert response.content == b"body"
        assert H not in response
        assert "RobotsTagMiddleware" in caplog.text


# ---- the decorator and the helper ----------------------------------------------------


class TestDecorator:
    def test_sets_the_header_without_the_middleware(self):
        view = x_robots_tag("noindex, nofollow")(lambda request: HttpResponse("x"))
        assert view(rf.get("/"))[H] == "noindex, nofollow"

    def test_accepts_directives_and_dicts(self):
        assert x_robots_tag(RobotsDirectives(index=False))(lambda r: HttpResponse())(rf.get("/"))[H] == "noindex"
        assert x_robots_tag({"noimageindex": True})(lambda r: HttpResponse())(rf.get("/"))[H] == "noimageindex"

    def test_async_view(self):
        @x_robots_tag("noindex")
        async def view(request):
            return HttpResponse("x")

        from asgiref.sync import iscoroutinefunction

        assert iscoroutinefunction(view)
        assert asyncio.run(view(rf.get("/")))[H] == "noindex"

    def test_class_based_view(self):
        class Report(View):
            def get(self, request):
                return HttpResponse("x")

        assert x_robots_tag("noindex")(Report.as_view())(rf.get("/"))[H] == "noindex"

    def test_keeps_wrapped_name(self):
        def invoice(request):
            return HttpResponse()

        assert x_robots_tag("noindex")(invoice).__name__ == "invoice"

    @pytest.mark.parametrize("value", ["", "noindex\r\nSet-Cookie: x", "max-snippet:abc", "googlé: noindex"])
    def test_invalid_literal_fails_when_decorating(self, value):
        with pytest.raises(ValueError):
            x_robots_tag(value)

    def test_wrong_type_fails_when_decorating(self):
        with pytest.raises(TypeError):
            x_robots_tag(5)

    def test_without_parentheses_explains(self):
        with pytest.raises(TypeError, match="x_robots_tag\\('noindex'\\)"):

            @x_robots_tag
            def view(request):
                return HttpResponse()

    def test_async_class_based_view(self):
        class AsyncReport(View):
            async def get(self, request):
                return HttpResponse("x")

        assert asyncio.run(x_robots_tag("noindex")(AsyncReport.as_view())(rf.get("/")))[H] == "noindex"

    def test_method_decorator_on_async_dispatch(self):
        from django.utils.decorators import method_decorator

        @method_decorator(x_robots_tag("noindex"), name="dispatch")
        class AsyncReport(View):
            async def get(self, request):
                return HttpResponse("x")

        assert asyncio.run(AsyncReport.as_view()(rf.get("/")))[H] == "noindex"

    def test_method_decorator_on_sync_dispatch(self):
        from django.utils.decorators import method_decorator

        @method_decorator(x_robots_tag("noindex"), name="dispatch")
        class Report(View):
            def get(self, request):
                return HttpResponse("x")

        assert Report.as_view()(rf.get("/"))[H] == "noindex"

    def test_non_2xx_responses_are_tagged_too(self):
        view = x_robots_tag("noindex")(lambda request: HttpResponse(status=404))
        assert view(rf.get("/"))[H] == "noindex"

    def test_header_set_inside_the_view_is_kept(self):
        def view(request):
            response = HttpResponse()
            response[H] = "noarchive"
            return response

        assert x_robots_tag("noindex")(view)(rf.get("/"))[H] == "noarchive"

    def test_set_robots_header(self):
        response = HttpResponse()
        response[H] = "noarchive"
        assert set_robots_header(response, {"index": False}) is response
        assert response[H] == "noindex"

    def test_set_robots_header_refuses_bad_values(self):
        response = HttpResponse()
        with pytest.raises(ValueError):
            set_robots_header(response, "noindex\nX-Evil: 1")
        assert H not in response

    def test_public_names_are_exported(self):
        assert extension.x_robots_tag is x_robots_tag
        assert extension.set_robots_header is set_robots_header
        assert {"x_robots_tag", "set_robots_header"} <= set(extension.__all__)

    def test_old_decorator_name_is_gone(self):
        from seo_suite import decorators

        assert not hasattr(decorators, "robots_tag")
        assert not hasattr(extension, "robots_tag")
        assert "robots_tag" not in extension.__all__


# ---- system checks -------------------------------------------------------------------


def _ids(messages):
    return [message.id for message in messages]


class TestChecks:
    def test_defaults_are_clean(self):
        assert seo_checks.check_robots_header_settings() == []
        assert seo_checks.check_robots_header_config() == []

    @pytest.mark.parametrize("value", ["yes", 1, None])
    def test_from_metadata_not_a_bool(self, value):
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_FROM_METADATA": value}):
            assert _ids(seo_checks.check_robots_header_settings()) == ["seo_suite.E032"]

    @pytest.mark.parametrize("rules", [{"pattern": "^/"}, "^/files/", 5])
    def test_rules_not_a_list(self, rules):
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": rules}):
            assert _ids(seo_checks.check_robots_header_settings()) == ["seo_suite.E032"]

    @pytest.mark.parametrize(
        "rule",
        [
            "^/files/",
            {"robots": "noindex"},
            {"pattern": "", "robots": "noindex"},
            {"pattern": "(", "robots": "noindex"},
            {"pattern": "^/a/", "robots": "noindex\r\nX: y"},
            {"pattern": "^/a/", "robots": "max-snippet:abc"},
            {"pattern": "^/a/", "robots": ""},
            {"pattern": "^/a/", "robots": 5},
            {"pattern": "^/a/", "robots": "noindex", "content_types": "application/pdf"},
            {"pattern": "^/a/", "robots": "noindex", "content_types": ["pdf"]},
            {"pattern": "^/a/", "robots": "noindex", "content_types": []},
            {"pattern": "^/a/", "robots": "noindex", "path": "^/b/"},
        ],
    )
    def test_bad_rule(self, rule):
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": [FILES_RULE, rule]}):
            messages = seo_checks.check_robots_header_settings()
        assert _ids(messages) == ["seo_suite.E032"]
        assert "[1]" in messages[0].msg

    def test_good_rules(self):
        rules = [FILES_RULE, PDF_RULE, {"pattern": "^/m/", "robots": "noimageindex", "content_types": ["image/*"]}]
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": rules}):
            assert seo_checks.check_robots_header_settings() == []
            assert seo_checks.check_robots_header_config() == []

    @pytest.mark.parametrize("pattern", [r".*\.pdf$", r"^.*/draft/", r"(.*)/x/", r"^(?:.*)/x/"])
    def test_leading_any_warns(self, pattern):
        rule = {"pattern": pattern, "robots": "noindex"}
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": [rule]}):
            assert _ids(seo_checks.check_robots_header_config()) == ["seo_suite.W035"]

    @pytest.mark.parametrize("pattern", [r"^/downloads/.*\.pdf$", r"\.pdf$", r"/draft/"])
    def test_other_patterns_do_not_get_w035(self, pattern):
        rule = {"pattern": pattern, "robots": "noindex"}
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": [rule]}):
            assert seo_checks.check_robots_header_config() == []

    @pytest.mark.parametrize("pattern", ["^/", "^", "/", "^/(?:x)?"])
    def test_whole_site_pattern_warns(self, pattern):
        rule = {"pattern": pattern, "robots": "noindex"}
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": [rule]}):
            assert _ids(seo_checks.check_robots_header_config()) == ["seo_suite.W034"]

    def test_home_page_rule_does_not_warn(self):
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": [{"pattern": r"^/$", "robots": "noindex"}]}):
            assert seo_checks.check_robots_header_config() == []

    def test_whole_site_pattern_narrowed_to_files_does_not_warn(self):
        rule = {"pattern": "^/", "robots": "noindex", "content_types": ["application/pdf"]}
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": [rule]}):
            assert seo_checks.check_robots_header_config() == []

    def test_whole_site_pattern_narrowed_to_html_warns(self):
        rule = {"pattern": "^/", "robots": "noindex", "content_types": ["text/html"]}
        with override_settings(SEO_SUITE={"ROBOTS_HEADER_RULES": [rule]}):
            assert _ids(seo_checks.check_robots_header_config()) == ["seo_suite.W034"]

    @pytest.mark.parametrize("conf", [{"ROBOTS_HEADER_RULES": [FILES_RULE]}, FROM_METADATA])
    def test_settings_without_the_middleware(self, conf):
        with override_settings(SEO_SUITE=conf, MIDDLEWARE=[]):
            messages = seo_checks.check_robots_header_config()
        assert _ids(messages) == ["seo_suite.W036"]
        assert "MIDDLEWARE" in messages[0].msg

    def test_subclass_counts_as_the_middleware(self):
        middleware = ["tests.test_checks.CustomRobotsTagMiddleware"]
        with override_settings(SEO_SUITE=FROM_METADATA, MIDDLEWARE=middleware):
            assert seo_checks.check_robots_header_config() == []

    def test_registered(self):
        assert seo_checks.check_robots_header_settings in seo_checks.ALL_CHECKS
        assert seo_checks.check_robots_header_config in seo_checks.ALL_CHECKS

    def test_malformed_values_never_raise(self):
        conf = {"ROBOTS_HEADER_RULES": [None, 5, {"pattern": 5}], "ROBOTS_HEADER_FROM_METADATA": object()}
        with override_settings(SEO_SUITE=conf):
            for check in seo_checks.ALL_CHECKS:
                check()
