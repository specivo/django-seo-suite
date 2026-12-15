"""Non-production indexing guard: settings, host mode, resolver, robots.txt, header, sitemap, admin."""

import asyncio
import io
import types

import pytest
from asgiref.sync import iscoroutinefunction
from django.apps import apps
from django.db import connection
from django.http import FileResponse, HttpResponse, HttpResponseNotFound, StreamingHttpResponse
from django.template import RequestContext, Template
from django.test import Client, RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from django.views.generic import TemplateView

from seo_suite import extension
from seo_suite.guard import GUARD_ROBOTS, GUARD_ROBOTS_TXT, apply_indexing_guard, indexing_blocked
from seo_suite.metadata import SeoMetadata
from seo_suite.middleware import RobotsTagMiddleware
from seo_suite.models import RobotsTxt
from seo_suite.providers import Context
from seo_suite.providers.view_mixin import SeoViewMixin
from seo_suite.resolver import Resolver
from seo_suite.sitemaps import SeoSitemap
from tests.testapp.models import Page

pytestmark = pytest.mark.django_db

rf = RequestFactory()

GUARD_ON = {"INDEXING_GUARD": True, "DEFAULTS": {"robots": "index,follow"}}
HOSTS = ["staging.example.com", ".preview.example.org"]
GUARD_HOSTS = {**GUARD_ON, "INDEXING_GUARD_HOSTS": HOSTS}
NOINDEX_META = '<meta name="robots" content="noindex, nofollow">'

# ---- a small URLconf for the full-stack tests (ROOT_URLCONF = this module) --------

HEAD = "{% load seo_suite %}<html><head>{% seo_head %}</head><body>page</body></html>"


class MixinPage(SeoViewMixin, TemplateView):
    seo_title = "Mixin page"
    seo_robots = "index,follow"

    def render_to_response(self, context, **response_kwargs):
        return HttpResponse(Template(HEAD).render(RequestContext(self.request, context)))


def processor_page(request):
    # No SeoViewMixin: ``seo`` comes from the context processor.
    return HttpResponse(Template(HEAD).render(RequestContext(request, {})))


def plain_page(request):
    return HttpResponse("plain")


def not_found_page(request, exception=None):
    # A 404 page that renders the SEO head, as a real site's 404 template does.
    return HttpResponseNotFound(Template(HEAD).render(RequestContext(request, {})))


handler404 = not_found_page

urlpatterns = [
    path("mixin/", MixinPage.as_view()),
    path("processor/", processor_page),
    path("plain/", plain_page),
    path("", include("seo_suite.urls")),
]


@pytest.fixture
def full_stack(settings):
    settings.ROOT_URLCONF = __name__


# ---- the switch ------------------------------------------------------------------


class TestSwitch:
    def test_off_by_default(self):
        assert indexing_blocked(rf.get("/")) is False

    def test_on_blocks_every_request(self):
        with override_settings(SEO_SUITE=GUARD_ON):
            assert indexing_blocked(rf.get("/")) is True
            assert indexing_blocked() is True

    @pytest.mark.parametrize("value", ["True", "1", 1, "yes", "False"])
    def test_only_the_value_true_switches_it_on(self, value):
        # A string from an environment variable never turns the guard on (E030 reports it).
        with override_settings(SEO_SUITE={"INDEXING_GUARD": value}):
            assert indexing_blocked(rf.get("/")) is False

    def test_public_names_are_exported(self):
        assert extension.indexing_blocked is indexing_blocked
        assert extension.apply_indexing_guard is apply_indexing_guard
        assert {"indexing_blocked", "apply_indexing_guard"} <= set(extension.__all__)


class TestHostMode:
    def _blocked(self, host, **conf):
        with override_settings(SEO_SUITE={**GUARD_HOSTS, **conf}, ALLOWED_HOSTS=["*"]):
            return indexing_blocked(rf.get("/", HTTP_HOST=host))

    def test_listed_host_is_blocked(self):
        assert self._blocked("staging.example.com") is True

    def test_listed_host_with_port_is_blocked(self):
        assert self._blocked("staging.example.com:8443") is True

    def test_host_case_is_ignored(self):
        assert self._blocked("Staging.Example.COM") is True

    def test_unlisted_host_is_not_blocked(self):
        assert self._blocked("other.example.net") is False

    def test_production_like_host_is_not_blocked(self):
        assert self._blocked("www.example.com") is False
        assert self._blocked("example.com") is False

    def test_leading_dot_matches_domain_and_subdomains(self):
        assert self._blocked("preview.example.org") is True
        assert self._blocked("pr-12.preview.example.org") is True
        assert self._blocked("notpreview.example.org") is False

    def test_star_matches_every_host(self):
        assert self._blocked("anything.example", INDEXING_GUARD_HOSTS=["*"]) is True

    def test_disallowed_host_is_blocked(self):
        # The guard is on in this deployment, so a host Django refuses fails closed.
        with override_settings(SEO_SUITE=GUARD_HOSTS, ALLOWED_HOSTS=["www.example.com"]):
            assert indexing_blocked(rf.get("/", HTTP_HOST="evil.example")) is True

    def test_no_request_in_host_mode_is_not_blocked(self):
        # A process with a host list also serves production hosts: output with no
        # request (a command, a task) must not be noindexed.
        with override_settings(SEO_SUITE=GUARD_HOSTS):
            assert indexing_blocked() is False
            finalized = SeoMetadata.partial(robots="index,follow").finalize()
            apply_indexing_guard(finalized, Context())
        assert finalized.robots == "index, follow"

    def test_trailing_dot_host_is_blocked(self):
        # Django accepts "staging.example.com." as the listed host; so must the guard.
        assert self._blocked("staging.example.com.") is True
        assert self._blocked("staging.example.com.:443") is True
        assert self._blocked("pr-1.preview.example.org.") is True

    def test_explicit_host_wins(self):
        with override_settings(SEO_SUITE=GUARD_HOSTS):
            assert indexing_blocked(host="staging.example.com") is True
            assert indexing_blocked(host="www.example.com") is False

    def test_hosts_without_guard_do_nothing(self):
        with override_settings(SEO_SUITE={"INDEXING_GUARD_HOSTS": HOSTS}, ALLOWED_HOSTS=["*"]):
            assert indexing_blocked(rf.get("/", HTTP_HOST="staging.example.com")) is False

    @pytest.mark.parametrize("value", [None, "", 0])
    def test_falsy_malformed_list_never_blocks_every_host(self, value):
        # e.g. os.environ.get("STAGING_HOSTS", "") with the variable missing in production.
        assert self._blocked("www.example.com", INDEXING_GUARD_HOSTS=value) is False

    def test_malformed_list_blocks_nothing_listed(self):
        # Fail-safe direction: a broken list leaves hosts indexable, it never widens the guard.
        assert self._blocked("staging.example.com", INDEXING_GUARD_HOSTS=[None, 3]) is False

    def test_bare_string_matches_nothing(self):
        # Malformed like any other non-list (E030 reports it): never widens the guard.
        assert self._blocked("staging.example.com", INDEXING_GUARD_HOSTS="staging.example.com") is False

    def test_broken_request_is_logged_and_fails_closed(self, caplog):
        request = rf.get("/")

        def boom():
            raise RuntimeError("broken")

        request.get_host = boom
        with override_settings(SEO_SUITE=GUARD_HOSTS):
            assert indexing_blocked(request) is True
        assert "could not read the request host" in caplog.text


# ---- resolved robots meta -----------------------------------------------------------


@pytest.mark.usefixtures("full_stack")
class TestRobotsMeta:
    def test_mixin_page_renders_noindex(self):
        with override_settings(SEO_SUITE=GUARD_ON):
            body = Client().get("/mixin/").content.decode()
        assert NOINDEX_META in body
        assert "index, follow" not in body

    def test_context_processor_page_renders_noindex(self):
        with override_settings(SEO_SUITE=GUARD_ON):
            body = Client().get("/processor/").content.decode()
        assert NOINDEX_META in body

    def test_guard_off_keeps_the_page_value(self):
        body = Client().get("/mixin/").content.decode()
        assert '<meta name="robots" content="index, follow">' in body

    def test_host_mode_only_touches_listed_hosts(self):
        with override_settings(SEO_SUITE=GUARD_HOSTS, ALLOWED_HOSTS=["*"]):
            staging = Client().get("/mixin/", HTTP_HOST="staging.example.com").content.decode()
            production = Client().get("/mixin/", HTTP_HOST="www.example.com").content.decode()
        assert NOINDEX_META in staging
        assert '<meta name="robots" content="index, follow">' in production

    def test_signal_receivers_see_the_guarded_value(self):
        from seo_suite.signals import seo_metadata_resolved

        seen = []

        def receiver(metadata, **kwargs):
            seen.append(metadata.robots)

        seo_metadata_resolved.connect(receiver)
        try:
            with override_settings(SEO_SUITE=GUARD_ON):
                Resolver().resolve(Context(request=rf.get("/"), path="/"))
        finally:
            seo_metadata_resolved.disconnect(receiver)
        assert seen == [GUARD_ROBOTS]

    def test_signal_receivers_cannot_undo_the_guard(self):
        from seo_suite.signals import seo_metadata_resolved

        def receiver(metadata, **kwargs):
            metadata.robots = "index, follow"

        seo_metadata_resolved.connect(receiver)
        try:
            with override_settings(SEO_SUITE=GUARD_ON):
                finalized = Resolver().resolve(Context(request=rf.get("/"), path="/"))
        finally:
            seo_metadata_resolved.disconnect(receiver)
        assert finalized.robots == GUARD_ROBOTS

    def test_apply_indexing_guard_for_custom_resolvers(self):
        finalized = SeoMetadata.partial(robots="index,follow").finalize()
        with override_settings(SEO_SUITE=GUARD_ON):
            apply_indexing_guard(finalized, Context(request=rf.get("/")))
        assert finalized.robots == GUARD_ROBOTS


class TestGuardIsNotCached:
    def test_guard_value_never_reaches_the_cache(self):
        page = Page.objects.create(title="Original", slug="cached")
        cache_on = {"CACHE_TTL": 300, "DEFAULTS": {"robots": "index,follow"}}
        resolver = Resolver()
        with override_settings(SEO_SUITE={**cache_on, "INDEXING_GUARD": True}):
            guarded = resolver.resolve(Context(object=page, language="en"))
        assert guarded.robots == GUARD_ROBOTS

        page.title = "Changed in memory"  # no save: an unchanged key means a cache hit
        with override_settings(SEO_SUITE=cache_on):
            second = resolver.resolve(Context(object=page, language="en"))
        assert second.title == "Original"  # served from the cache the guarded run filled
        assert second.robots == "index, follow"


# ---- robots.txt ---------------------------------------------------------------------


@pytest.mark.usefixtures("full_stack")
class TestRobotsTxt:
    def _active(self):
        RobotsTxt.objects.create(content="User-agent: *\nAllow: /").activate()

    def test_disallow_all_without_sitemap_lines_and_queries(self, django_assert_num_queries):
        self._active()
        conf = {**GUARD_ON, "ROBOTS_SITEMAP_URLS": ["/sitemap.xml"], "ROBOTS_CACHE_TTL": 300}
        with override_settings(SEO_SUITE=conf), django_assert_num_queries(0):
            response = Client().get("/robots.txt")
        assert response.content.decode() == GUARD_ROBOTS_TXT
        assert response["Content-Type"].startswith("text/plain")
        assert "Sitemap:" not in response.content.decode()

    def test_robots_txt_switch_off_serves_the_normal_file(self):
        self._active()
        with override_settings(SEO_SUITE={**GUARD_ON, "INDEXING_GUARD_ROBOTS_TXT": False}):
            body = Client().get("/robots.txt").content.decode()
        assert body == "User-agent: *\nAllow: /\n"

    def test_unlisted_host_serves_the_normal_file(self):
        self._active()
        with override_settings(SEO_SUITE=GUARD_HOSTS, ALLOWED_HOSTS=["*"]):
            staging = Client().get("/robots.txt", HTTP_HOST="staging.example.com").content.decode()
            production = Client().get("/robots.txt", HTTP_HOST="www.example.com").content.decode()
        assert staging == GUARD_ROBOTS_TXT
        assert production == "User-agent: *\nAllow: /\n"

    def test_guard_bypasses_the_body_cache(self):
        self._active()
        conf = {"ROBOTS_CACHE_TTL": 300}
        with override_settings(SEO_SUITE={**conf, "INDEXING_GUARD": True}):
            Client().get("/robots.txt")
        with override_settings(SEO_SUITE=conf):
            body = Client().get("/robots.txt").content.decode()
        assert body == "User-agent: *\nAllow: /\n"


# ---- X-Robots-Tag -------------------------------------------------------------------


def _middleware(response):
    return RobotsTagMiddleware(lambda request: response)


class TestRobotsTagMiddleware:
    def test_html_response(self):
        with override_settings(SEO_SUITE=GUARD_ON):
            response = _middleware(HttpResponse("<html></html>"))(rf.get("/"))
        assert response["X-Robots-Tag"] == GUARD_ROBOTS

    def test_guard_off_leaves_the_response_alone(self):
        response = _middleware(HttpResponse("x"))(rf.get("/"))
        assert "X-Robots-Tag" not in response

    def test_file_response(self):
        with override_settings(SEO_SUITE=GUARD_ON):
            response = _middleware(FileResponse(io.BytesIO(b"%PDF-1.4"), filename="a.pdf"))(rf.get("/a.pdf"))
        assert response["X-Robots-Tag"] == GUARD_ROBOTS
        assert b"".join(response.streaming_content) == b"%PDF-1.4"

    def test_streaming_response_is_not_consumed(self):
        consumed = []

        def stream():
            consumed.append(True)
            yield b"chunk"

        with override_settings(SEO_SUITE=GUARD_ON):
            response = _middleware(StreamingHttpResponse(stream()))(rf.get("/"))
        assert response["X-Robots-Tag"] == GUARD_ROBOTS
        assert consumed == []
        assert b"".join(response.streaming_content) == b"chunk"

    def test_combines_with_an_app_header(self):
        app_response = HttpResponse("x")
        app_response["X-Robots-Tag"] = "noarchive"
        with override_settings(SEO_SUITE=GUARD_ON):
            response = _middleware(app_response)(rf.get("/"))
        assert response["X-Robots-Tag"] == "noindex, nofollow, noarchive"

    @pytest.mark.parametrize("value", ["noindex, nofollow", "noindex,nofollow", "NOINDEX", "nofollow"])
    def test_same_app_header_is_not_doubled(self, value):
        app_response = HttpResponse("x")
        app_response["X-Robots-Tag"] = value
        with override_settings(SEO_SUITE=GUARD_ON):
            response = _middleware(app_response)(rf.get("/"))
        assert response["X-Robots-Tag"] == GUARD_ROBOTS

    def test_crawler_scoped_app_header_is_replaced(self):
        app_response = HttpResponse("x")
        app_response["X-Robots-Tag"] = "googlebot: index, follow"
        with override_settings(SEO_SUITE=GUARD_ON):
            response = _middleware(app_response)(rf.get("/"))
        assert response["X-Robots-Tag"] == GUARD_ROBOTS

    def test_host_mode(self):
        with override_settings(SEO_SUITE=GUARD_HOSTS, ALLOWED_HOSTS=["*"]):
            staging = _middleware(HttpResponse("x"))(rf.get("/", HTTP_HOST="staging.example.com"))
            production = _middleware(HttpResponse("x"))(rf.get("/", HTTP_HOST="www.example.com"))
        assert staging["X-Robots-Tag"] == GUARD_ROBOTS
        assert "X-Robots-Tag" not in production

    def test_async(self):
        async def get_response(request):
            return HttpResponse("x")

        middleware = RobotsTagMiddleware(get_response)
        assert iscoroutinefunction(middleware)
        with override_settings(SEO_SUITE=GUARD_ON):
            response = asyncio.run(middleware(rf.get("/")))
        assert response["X-Robots-Tag"] == GUARD_ROBOTS

    def test_async_guard_off_leaves_the_response_alone(self):
        async def get_response(request):
            return HttpResponse("x")

        response = asyncio.run(RobotsTagMiddleware(get_response)(rf.get("/")))
        assert "X-Robots-Tag" not in response

    def test_sync_instance_is_not_a_coroutine(self):
        assert not iscoroutinefunction(RobotsTagMiddleware(lambda request: HttpResponse("x")))

    @pytest.mark.usefixtures("full_stack")
    def test_full_stack_404_and_disallowed_host(self):
        with override_settings(SEO_SUITE=GUARD_HOSTS, ALLOWED_HOSTS=["www.example.com"]):
            missing = Client().get("/missing/", HTTP_HOST="www.example.com")
            refused = Client().get("/plain/", HTTP_HOST="evil.example")
        assert missing.status_code == 404
        assert "X-Robots-Tag" not in missing  # a production host: untouched
        assert refused["X-Robots-Tag"] == GUARD_ROBOTS  # DisallowedHost fails closed


# ---- request cost -----------------------------------------------------------------


def _count(url, conf):
    with override_settings(SEO_SUITE=conf), CaptureQueriesContext(connection) as ctx:
        response = Client().get(url)
    return response, len(ctx.captured_queries)


@pytest.mark.usefixtures("full_stack")
class TestRequestCost:
    @pytest.mark.parametrize("conf", [{}, GUARD_ON], ids=["guard-off", "guard-on"])
    def test_plain_200_adds_no_queries(self, conf, django_assert_num_queries):
        with override_settings(SEO_SUITE=conf), django_assert_num_queries(0):
            ok = Client().get("/plain/")
        assert ok.status_code == 200

    def test_seo_404_page_costs_the_same_with_the_guard_on(self):
        Client().get("/missing/")  # warm per-process caches
        off, queries_off = _count("/missing/", {"DEFAULTS": {"robots": "index,follow"}})
        on, queries_on = _count("/missing/", GUARD_ON)
        assert (off.status_code, on.status_code) == (404, 404)
        assert NOINDEX_META in on.content.decode()
        assert queries_on == queries_off

    def test_seo_page_costs_the_same_with_the_guard_on(self):
        Client().get("/mixin/")  # warm per-process caches (the sites framework caches the Site)
        off, queries_off = _count("/mixin/", {"DEFAULTS": {"robots": "index,follow"}})
        on, queries_on = _count("/mixin/", GUARD_ON)
        assert (off.status_code, on.status_code) == (200, 200)
        assert queries_on == queries_off


# ---- sitemaps -----------------------------------------------------------------------


class _Item:
    def get_absolute_url(self):
        return "/item/"

    def get_seo_metadata(self, context=None):
        return SeoMetadata.partial()


class _ItemSitemap(SeoSitemap):
    def items(self):
        return [_Item()]


def _site(domain):
    return types.SimpleNamespace(domain=domain, name=domain)


class TestSitemap:
    def test_guard_renders_no_urls(self):
        with override_settings(SEO_SUITE=GUARD_ON):
            assert _ItemSitemap().get_urls(protocol="https", site=_site("example.com")) == []

    def test_guard_off_lists_items(self):
        urls = _ItemSitemap().get_urls(protocol="https", site=_site("example.com"))
        assert [url["location"] for url in urls] == ["https://example.com/item/"]

    def test_guard_skips_item_resolution_for_the_index(self):
        # Django's index view counts pages through the paginator, outside get_urls.
        resolved = []

        class _Counting(_ItemSitemap):
            def _seo_compute(self, item, language, site_id):
                resolved.append(item)
                return None

        with override_settings(SEO_SUITE=GUARD_ON):
            sitemap = _Counting()
            assert sitemap.paginator.count == 0
        assert resolved == []

    def test_host_mode_uses_the_sitemap_domain(self):
        with override_settings(SEO_SUITE=GUARD_HOSTS):
            assert _ItemSitemap().get_urls(protocol="https", site=_site("staging.example.com")) == []
            assert len(_ItemSitemap().get_urls(protocol="https", site=_site("www.example.com"))) == 1


# ---- admin ------------------------------------------------------------------------

NOTICE = "Indexing guard is on"

ADMIN_PAGES = [
    ("seo_suite", "/admin/seo_suite/robotstxt/"),
    ("seo_suite", "/admin/seo_suite/robotstxt/add/"),
    ("seo_suite.contrib.seopath", "/admin/seo_suite_seopath/seopath/"),
    ("seo_suite.contrib.seopath", "/admin/seo_suite_seopath/seopath/add/"),
    ("seo_suite.contrib.seoobject", "/admin/seo_suite_seoobject/seoobject/"),
    ("seo_suite.contrib.seoobject", "/admin/seo_suite_seoobject/seoobject/add/"),
]


@pytest.fixture
def admin_client_logged_in(django_user_model):
    user = django_user_model.objects.create_superuser("admin", "admin@example.com", "pw")
    client = Client()
    client.force_login(user)
    return client


class TestAdminNotice:
    @pytest.mark.parametrize(("app", "url"), ADMIN_PAGES)
    def test_notice_shown_while_guard_is_on(self, app, url, admin_client_logged_in):
        if not apps.is_installed(app):
            pytest.skip(f"{app} is not installed in this variant")
        with override_settings(SEO_SUITE=GUARD_ON):
            response = admin_client_logged_in.get(url)
        assert response.status_code == 200
        assert NOTICE in response.content.decode()

    def test_no_notice_while_guard_is_off(self, admin_client_logged_in):
        response = admin_client_logged_in.get("/admin/seo_suite/robotstxt/")
        assert NOTICE not in response.content.decode()

    def test_notice_on_a_form_shown_again_after_an_invalid_post(self, admin_client_logged_in):
        with override_settings(SEO_SUITE=GUARD_ON):
            response = admin_client_logged_in.post("/admin/seo_suite/robotstxt/add/", {"site_id": "x"})
        assert response.status_code == 200
        assert response.content.decode().count(NOTICE) == 1

    def test_notice_not_repeated_on_post(self, admin_client_logged_in):
        with override_settings(SEO_SUITE=GUARD_ON):
            response = admin_client_logged_in.post("/admin/seo_suite/robotstxt/add/", {"content": "x"}, follow=True)
        assert response.content.decode().count(NOTICE) == 1
