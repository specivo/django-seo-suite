"""IndexNow core: settings, key file, HTTP client, URL building, ``seo_indexnow submit``, checks.

No test reaches the network: every request goes through ``FakeOpener`` and the
autouse ``_no_network`` fixture (tests/conftest.py) refuses any other socket.
"""

import datetime
import json
import logging
import os
import socket
import urllib.error
import urllib.request
from io import StringIO

import pytest
from django.apps import apps as django_apps
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import Resolver404, resolve, reverse
from django.views.debug import SafeExceptionReporterFilter

from seo_suite.indexnow import ENDPOINTS, MAX_URLS_PER_REQUEST, IndexNowKeyView, indexnow_config, post_urls
from seo_suite.indexnow import client as client_module
from seo_suite.indexnow.building import is_submittable, key_location_for, key_scope, listed_urls, public_sections
from seo_suite.indexnow.checks import check_indexnow_config, check_indexnow_settings
from seo_suite.indexnow.client import parse_retry_after
from seo_suite.indexnow.config import parse
from seo_suite.sitemaps import SeoSitemap
from tests.indexnow_helpers import HOST, KEY, FakeOpener, indexnow_settings
from tests.testapp.models import Article

pytestmark = pytest.mark.django_db

_HAS_APP = django_apps.is_installed("seo_suite.contrib.indexnow")


class PublishedSitemap(SeoSitemap):
    """Articles whose slug does not start with ``draft`` (a draft is not in ``items()``)."""

    def items(self):
        return Article.objects.exclude(slug__startswith="draft")


class SecretSitemap(SeoSitemap):
    def items(self):
        return Article.objects.filter(slug__startswith="secret")


SECTIONS = {"articles": PublishedSitemap}


@pytest.fixture
def opener(monkeypatch):
    fake = FakeOpener()
    monkeypatch.setattr(client_module, "OPENER", fake)
    return fake


@pytest.fixture
def on(settings, opener):
    settings.SEO_SUITE = indexnow_settings({**settings.SEO_SUITE, "SITEMAPS": SECTIONS})
    return opener


def _noindex(monkeypatch):
    """Articles whose slug starts with ``noidx`` resolve ``robots = noindex``."""
    from seo_suite.metadata import SeoMetadata

    def get_seo_metadata(self, context=None):
        return SeoMetadata.partial(robots="noindex") if self.slug.startswith("noidx") else SeoMetadata.partial()

    monkeypatch.setattr(Article, "get_seo_metadata", get_seo_metadata, raising=False)


def _articles(*slugs):
    return [Article.objects.create(title=slug, slug=slug) for slug in slugs]


# -- off by default: installing changes nothing ----------------------------------------------------
class TestOffByDefault:
    def test_no_key_file_route(self, client):
        with pytest.raises(Resolver404):
            resolve(f"/{KEY}.txt")
        assert client.get(f"/{KEY}.txt").status_code == 404

    def test_config_off(self):
        assert indexnow_config().enabled is False
        assert indexnow_config().key is None

    def test_post_urls_makes_no_request(self, opener):
        result = post_urls(HOST, [f"https://{HOST}/a/"])
        assert result.status is None and opener.requests == []

    def test_submit_command_sends_nothing(self, opener):
        command, err = _command("submit", f"https://{HOST}/a/")
        assert command.exit_code == 1 and "not configured" in err
        assert opener.requests == []

    def test_no_check_message(self):
        assert check_indexnow_settings() == [] and check_indexnow_config() == []

    def test_other_txt_paths_fall_through(self, settings):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        for path in ("/security.txt", "/llms-full.txt", f"/{KEY[:-1]}x.txt", "/robots-old.txt"):
            with pytest.raises(Resolver404):
                resolve(path)


# -- settings -------------------------------------------------------------------------------------------
class TestConfig:
    def test_defaults(self):
        config = parse({"KEY": KEY})
        assert config.enabled and config.endpoint_url == "https://api.indexnow.org/indexnow"
        assert (config.timeout, config.max_age_days, config.enqueue_on_save) == (10, 7, True)

    @pytest.mark.parametrize("key", ["short", "x" * 129, "has space1", "under_score", "ключключключ", 12345678])
    def test_bad_key(self, key):
        config = parse({"KEY": key})
        assert not config.enabled and config.key_problems and config.key is None

    @pytest.mark.parametrize(
        "raw",
        [
            {"KEY": KEY, "ENDPOINT": "https://evil.example/indexnow"},
            {"KEY": KEY, "ENDPOINT": "google"},
            {"KEY": KEY, "TIMEOUT": 0},
            {"KEY": KEY, "TIMEOUT": 31},
            {"KEY": KEY, "TIMEOUT": True},
            {"KEY": KEY, "MAX_AGE_DAYS": 0},
            {"KEY": KEY, "ENQUEUE_ON_SAVE": "yes"},
            {"KEY": KEY, "KEY_LOCATION": "https://other.example/key.txt"},
            {"KEY": KEY, "KEY_LOCATION": "/../key.txt"},
            {"KEY": KEY, "SURPRISE": 1},
            ["not", "a", "dict"],
        ],
    )
    def test_malformed_turns_it_off(self, raw):
        config = parse(raw)
        assert not config.enabled and config.problems

    def test_endpoints_are_https_and_fixed(self):
        assert all(url.startswith("https://") and url.endswith("/indexnow") for url in ENDPOINTS.values())

    def test_repr_hides_key(self):
        assert KEY not in repr(parse({"KEY": KEY}))

    def test_error_reports_mask_the_key(self, settings):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        safe = SafeExceptionReporterFilter().get_safe_settings()
        assert KEY not in repr(safe["SEO_SUITE"])

    def test_follows_override_settings(self, settings):
        assert not indexnow_config().enabled
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        assert indexnow_config().enabled


# -- the key file ----------------------------------------------------------------------------------
class TestKeyView:
    def test_right_key(self, settings, client, django_assert_num_queries):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        with django_assert_num_queries(0):
            response = client.get(f"/{KEY}.txt")
        assert response.status_code == 200
        assert response.content.decode() == KEY
        assert response["Content-Type"] == "text/plain; charset=utf-8"
        assert response["X-Robots-Tag"] == "noindex"

    def test_head(self, settings, client):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        assert client.head(f"/{KEY}.txt").status_code == 200

    def test_post_not_allowed(self, settings, client):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        assert client.post(f"/{KEY}.txt").status_code == 405

    def test_wrong_key_404(self, settings, client):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        assert client.get(f"/{KEY[::-1]}.txt").status_code == 404
        assert client.get(f"/{KEY.upper()}.txt").status_code == 404

    def test_reverse(self, settings):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        assert reverse("seo_suite:indexnow_key", kwargs={"key": KEY}) == f"/{KEY}.txt"
        assert resolve(f"/{KEY}.txt").func.view_class is IndexNowKeyView

    def test_not_served_with_key_location(self, settings, client):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE, KEY_LOCATION="/keys/k.txt")
        assert client.get(f"/{KEY}.txt").status_code == 404

    def test_invalid_key_not_served(self, settings, client):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXNOW": {"KEY": "bad key!"}}
        assert client.get("/bad key!.txt").status_code == 404

    def test_guard_hides_key(self, settings, client):
        settings.SEO_SUITE = {**indexnow_settings(settings.SEO_SUITE), "INDEXING_GUARD": True}
        assert client.get(f"/{KEY}.txt").status_code == 404

    def test_debug_404_does_not_print_key(self, settings, client):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        settings.DEBUG = True
        response = client.get("/no-such-page/")
        assert response.status_code == 404
        assert KEY not in response.content.decode()


# -- the HTTP client ------------------------------------------------------------------------------------
def _config(**extra):
    return parse({"KEY": KEY, **extra})


class TestClient:
    def test_request_shape(self):
        opener = FakeOpener(200)
        result = post_urls(HOST, [f"https://{HOST}/a/", f"http://{HOST}/b/"], config=_config(TIMEOUT=7), opener=opener)
        assert result.ok and result.status == 200 and result.urls == 2
        (request,) = opener.requests
        assert request.url == "https://api.indexnow.org/indexnow" and request.method == "POST"
        assert request.body == {"host": HOST, "key": KEY, "urlList": [f"https://{HOST}/a/", f"http://{HOST}/b/"]}
        assert request.headers["content-type"] == "application/json; charset=utf-8"
        assert request.headers["user-agent"].startswith("django-seo-suite/")
        assert request.timeout == 7

    def test_key_location_sent(self):
        opener = FakeOpener(200)
        post_urls(
            HOST, [f"https://{HOST}/a/"], key_location=f"https://{HOST}/k/{KEY}.txt", config=_config(), opener=opener
        )
        assert opener.requests[0].body["keyLocation"] == f"https://{HOST}/k/{KEY}.txt"

    @pytest.mark.parametrize("name", sorted(ENDPOINTS))
    def test_endpoint_by_name(self, name):
        opener = FakeOpener(200)
        post_urls(HOST, [f"https://{HOST}/a/"], config=_config(ENDPOINT=name), opener=opener)
        assert opener.requests[0].url == ENDPOINTS[name]

    @pytest.mark.parametrize(
        ("answer", "ok", "rejected", "key_rejected", "retry"),
        [
            (200, True, False, False, False),
            (202, True, False, False, False),
            (400, False, True, False, False),
            (422, False, True, False, False),
            (403, False, False, True, False),
            (429, False, False, False, True),
            (500, False, False, False, True),
            (503, False, False, False, True),
            (301, False, False, False, True),
        ],
    )
    def test_statuses(self, answer, ok, rejected, key_rejected, retry):
        result = post_urls(HOST, [f"https://{HOST}/a/"], config=_config(), opener=FakeOpener(answer))
        assert (result.ok, result.rejected, result.key_rejected, result.retry) == (ok, rejected, key_rejected, retry)

    def test_retry_after_seconds(self):
        result = post_urls(
            HOST, [f"https://{HOST}/a/"], config=_config(), opener=FakeOpener((429, {"Retry-After": "120"}))
        )
        assert result.status == 429 and result.retry_after == 120

    def test_retry_after_date_and_cap(self):
        assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=1445412480 - 60) == 60
        assert parse_retry_after("999999999") == 24 * 3600
        assert parse_retry_after("soon") is None and parse_retry_after(None) is None

    @pytest.mark.parametrize(
        "error", [TimeoutError("timed out"), TimeoutError(), urllib.error.URLError("dns"), ConnectionResetError()]
    )
    def test_no_answer(self, error):
        result = post_urls(HOST, [f"https://{HOST}/a/"], config=_config(), opener=FakeOpener(error))
        assert result.status is None and result.retry and result.error

    def test_real_opener_follows_no_redirect(self):
        opener = client_module._build_opener()
        handlers = {type(handler) for handler in opener.handlers}
        assert urllib.request.HTTPRedirectHandler not in handlers
        assert urllib.request.HTTPHandler not in handlers  # https only
        assert urllib.request.FileHandler not in handlers

    def test_off_host_url_is_a_programming_error(self):
        opener = FakeOpener()
        with pytest.raises(ValueError, match="batch host"):
            post_urls(HOST, ["https://other.example/a/"], config=_config(), opener=opener)
        with pytest.raises(ValueError):
            post_urls(HOST, ["ftp://example.com/a/"], config=_config(), opener=opener)
        assert opener.requests == []

    def test_batch_limit(self):
        with pytest.raises(ValueError):
            post_urls(HOST, [f"https://{HOST}/{i}" for i in range(MAX_URLS_PER_REQUEST + 1)], config=_config())
        with pytest.raises(ValueError):
            post_urls(HOST, [], config=_config())

    def test_guard_blocks(self, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXING_GUARD": True}
        opener = FakeOpener()
        result = post_urls(HOST, [f"https://{HOST}/a/"], config=_config(), opener=opener)
        assert result.status is None and "guard" in result.error and opener.requests == []

    def test_logs_without_key_or_urls(self, caplog):
        caplog.set_level(logging.INFO, logger="seo_suite")
        post_urls(HOST, [f"https://{HOST}/private-path/"], config=_config(), opener=FakeOpener(403))
        text = caplog.text
        assert "status=403" in text and KEY not in text and "private-path" not in text

    def test_network_guard_refuses_real_sockets(self):
        # The autouse fixture: a missed mock fails instead of reaching the network.
        from tests.conftest import NetworkAccessInTests

        with pytest.raises(NetworkAccessInTests):
            socket.create_connection(("203.0.113.1", 443), timeout=1)

    def test_default_opener_would_open_a_socket_and_is_refused(self, monkeypatch):
        # Without the fake, post_urls reaches socket.connect, which the guard refuses: no packet leaves.
        monkeypatch.setattr(client_module, "OPENER", None)
        monkeypatch.setattr(
            socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 443))]
        )
        result = post_urls(HOST, [f"https://{HOST}/a/"], config=_config())
        assert result.status is None and result.error == "NetworkAccessInTests"


# -- building URLs --------------------------------------------------------------------------------
class TestBuilding:
    def test_is_submittable(self):
        assert is_submittable(f"https://{HOST}/a/", HOST)
        assert is_submittable(f"https://{HOST.upper()}/a/", HOST)
        assert not is_submittable("https://other.example/a/", HOST)
        assert not is_submittable(f"javascript://{HOST}/a/", HOST)
        assert not is_submittable(f"https://{HOST}/" + "a" * 2100, HOST)
        assert not is_submittable(f"https://{HOST}/help/x", HOST, scope="/catalog/")
        assert is_submittable(f"https://{HOST}/catalog/x", HOST, scope="/catalog/")

    def test_hidden_folder_never_submittable(self, settings):
        settings.SEO_SUITE = {
            **settings.SEO_SUITE,
            "SITEMAPS": {"articles": PublishedSitemap, "secret": SecretSitemap},
            "SITEMAP_HIDDEN": {"secret_path": "k7f3q9x2m4p8r1t6w3z5", "sections": ["secret"]},
        }
        assert not is_submittable(f"https://{HOST}/k7f3q9x2m4p8r1t6w3z5/sitemap.xml", HOST)
        assert not is_submittable(f"https://{HOST}/k7f3q9x2m4p8r1t6w3z5/page/", HOST)
        assert is_submittable(f"https://{HOST}/articles/a/", HOST)

    def test_hidden_sections_left_out(self, settings):
        settings.SEO_SUITE = {
            **settings.SEO_SUITE,
            "SITEMAPS": {"articles": PublishedSitemap, "secret": SecretSitemap},
            "SITEMAP_HIDDEN": {"secret_path": "k7f3q9x2m4p8r1t6w3z5", "sections": ["secret"]},
        }
        assert list(public_sections()) == ["articles"]

    def test_listed_urls_skip_drafts_and_noindex(self, on, monkeypatch):
        _noindex(monkeypatch)
        items = _articles("a", "noidx-b")
        site = type("S", (), {"domain": HOST})()
        urls = [url for _item, url in listed_urls(PublishedSitemap(), items, site)]
        assert urls == [f"https://{HOST}/articles/a/"]

    def test_listed_urls_empty_under_guard(self, on, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXING_GUARD": True}
        site = type("S", (), {"domain": HOST})()
        assert listed_urls(PublishedSitemap(), _articles("a"), site) == []

    def test_key_location_and_scope(self, settings):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        assert key_location_for("https", HOST) is None and key_scope() == "/"
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE, KEY_LOCATION="/catalog/key.txt")
        assert key_location_for("https", HOST) == f"https://{HOST}/catalog/key.txt"
        assert key_scope() == "/catalog/"


# -- seo_indexnow submit (no table) -----------------------------------------------------------------
def _command(*args):
    from seo_suite.management.commands.seo_indexnow import Command

    out, err = StringIO(), StringIO()
    command = Command(stdout=out, stderr=err)
    call_command(command, *args)
    return command, out.getvalue() + err.getvalue()


class TestSubmitCommand:
    def test_urls(self, on):
        command, output = _command("submit", f"https://{HOST}/a/", "https://other.example/b/")
        assert command.exit_code == 0
        assert on.urls == [f"https://{HOST}/a/"]
        assert "1 dropped" in output

    def test_hidden_folder_url_dropped(self, on, settings):
        settings.SEO_SUITE = {
            **settings.SEO_SUITE,
            "SITEMAPS": {"articles": PublishedSitemap, "secret": SecretSitemap},
            "SITEMAP_HIDDEN": {"secret_path": "k7f3q9x2m4p8r1t6w3z5", "sections": ["secret"]},
        }
        _command("submit", f"https://{HOST}/k7f3q9x2m4p8r1t6w3z5/sitemap.xml", f"https://{HOST}/k7f3q9x2m4p8r1t6w3z5/")
        assert on.requests == []

    def test_since(self, on, monkeypatch):
        _noindex(monkeypatch)
        old = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        new = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
        for slug, when in (("old", old), ("new", new), ("draft-new", new), ("noidx-new", new)):
            Article.objects.create(title=slug, slug=slug, updated_at=when)
        command, _output = _command("submit", "--since", "2026-11-30")
        assert command.exit_code == 0
        assert on.urls == [f"https://{HOST}/articles/new/"]

    def test_since_never_sends_hidden_sections(self, on, settings):
        settings.SEO_SUITE = {
            **settings.SEO_SUITE,
            "SITEMAPS": {"secret": SecretSitemap},
            "SITEMAP_HIDDEN": {"secret_path": "k7f3q9x2m4p8r1t6w3z5"},
        }
        Article.objects.create(title="s", slug="secret-1", updated_at=datetime.datetime.now(datetime.timezone.utc))
        command, _ = _command("submit", "--since-minutes", "60")
        assert command.exit_code == 0 and on.requests == []
        command, output = _command("submit", "--since-minutes", "60", "--section", "secret")
        assert command.exit_code == 1 and "hidden" in output and on.requests == []

    def test_guard_sends_nothing(self, on, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXING_GUARD": True}
        Article.objects.create(title="a", slug="a", updated_at=datetime.datetime.now(datetime.timezone.utc))
        _command("submit", f"https://{HOST}/a/")
        _command("submit", "--since-minutes", "5")
        assert on.requests == []

    def test_guard_host_mode(self, on, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXING_GUARD": True, "INDEXING_GUARD_HOSTS": [HOST]}
        _command("submit", f"https://{HOST}/a/")
        assert on.requests == []

    def test_dry_run(self, on):
        command, output = _command("submit", "--dry-run", f"https://{HOST}/a/")
        assert command.exit_code == 0 and on.requests == [] and "Would submit 1 URL" in output

    def test_batches_of_10000(self, on):
        urls = [f"https://{HOST}/p/{i}" for i in range(MAX_URLS_PER_REQUEST + 5)]
        _command("submit", *urls)
        assert [len(request.body["urlList"]) for request in on.requests] == [MAX_URLS_PER_REQUEST, 5]

    def test_failure_stops(self, on):
        on.answers = [(429, {"Retry-After": "60"})]
        urls = [f"https://{HOST}/p/{i}" for i in range(MAX_URLS_PER_REQUEST + 5)]
        command, output = _command("submit", *urls)
        assert command.exit_code == 1 and len(on.requests) == 1 and "429" in output

    def test_key_rejected(self, on):
        on.answers = [403]
        command, _ = _command("submit", f"https://{HOST}/a/")
        assert command.exit_code == 1

    def test_needs_urls_or_since(self, on):
        assert _command("submit")[0].exit_code == 1
        assert _command("submit", f"https://{HOST}/a/", "--since-minutes", "5")[0].exit_code == 1

    def test_max_seconds(self, on, monkeypatch):
        from seo_suite.indexnow import submit

        for i in range(3):
            Article.objects.create(title=f"a{i}", slug=f"a{i}", updated_at=datetime.datetime.now(datetime.timezone.utc))
        monkeypatch.setattr(submit, "PK_CHUNK", 1)
        ticks = iter(range(0, 1000, 10))
        monkeypatch.setattr(submit.time, "monotonic", lambda: next(ticks))
        command, _ = _command("submit", "--since-minutes", "5", "--max-seconds", "5")
        assert command.exit_code == 2


class TestOtherActions:
    def test_genkey(self):
        command, output = _command("genkey")
        key = output.strip()
        assert command.exit_code == 0 and len(key) == 32 and parse({"KEY": key}).enabled

    def test_status_hides_key(self, settings):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        command, output = _command("status")
        assert command.exit_code == 0 and KEY not in output and "on" in output

    @pytest.mark.skipif(_HAS_APP, reason="the queue app is installed")
    def test_send_needs_the_app(self, settings, opener):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        command, output = _command("send")
        assert command.exit_code == 1 and "seo_suite.contrib.indexnow" in output and opener.requests == []


# -- checks ---------------------------------------------------------------------------------------------
class TestChecks:
    def test_bad_key_e043_without_the_key(self, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXNOW": {"KEY": "bad key value"}}
        messages = check_indexnow_settings()
        assert [m.id for m in messages] == ["seo_suite.E043"]
        assert "bad key value" not in messages[0].msg

    def test_malformed_e044(self, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXNOW": {"KEY": KEY, "ENDPOINT": "x", "TIMEOUT": 99}}
        messages = check_indexnow_settings()
        assert {m.id for m in messages} == {"seo_suite.E044"} and len(messages) == 2
        assert all(KEY not in m.msg for m in messages)

    def test_valid_is_silent(self, settings):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        assert check_indexnow_settings() == [] and check_indexnow_config() == []

    @pytest.mark.skipif(django_apps.is_installed("django.contrib.sites"), reason="sites gives a host")
    def test_no_host_w043(self, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXNOW": {"KEY": KEY}}
        assert [m.id for m in check_indexnow_config()] == ["seo_suite.W043"]

    def test_key_file_not_routed_w044(self, settings):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        settings.ROOT_URLCONF = "tests.indexnow_urls"
        messages = check_indexnow_config()
        assert [m.id for m in messages] == ["seo_suite.W044"] and KEY not in messages[0].msg

    def test_key_location_silences_w044(self, settings):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE, KEY_LOCATION="/k/key.txt")
        settings.ROOT_URLCONF = "tests.indexnow_urls"
        assert check_indexnow_config() == []

    def test_prefixed_include_sends_key_location(self, settings):
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        settings.ROOT_URLCONF = "tests.indexnow_urls_prefixed"
        assert [m.id for m in check_indexnow_config()] == ["seo_suite.W044"]
        assert key_location_for("https", HOST) == f"https://{HOST}/shop/{KEY}.txt"
        assert key_scope() == "/shop/"


# -- request cost --------------------------------------------------------------------------------------------
class TestRequestCost:
    @pytest.mark.parametrize("path", ["/robots.txt", "/no-such-page/", "/sitemap.xml"])
    def test_ordinary_requests_unchanged(self, settings, client, path):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": SECTIONS}
        _articles("a")
        client.get(path)  # warm the per-process caches (the current Site) first
        with CaptureQueriesContext(connection) as off:
            response_off = client.get(path)
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE)
        settings.SEO_SUITE = {**settings.SEO_SUITE, "CANONICAL_DOMAIN": None}
        with CaptureQueriesContext(connection) as on:
            response_on = client.get(path)
        assert len(on) == len(off)
        assert response_on.status_code == response_off.status_code
        assert response_on.content == response_off.content


# -- the real endpoint (deselected; pytest -m live_indexnow) ---------------------------------------------
@pytest.mark.live_indexnow
def test_live_endpoint():
    """Posts one URL to the real endpoint. Needs SEO_SUITE_LIVE_INDEXNOW_URL and _KEY, served on that host."""
    url, key = os.environ.get("SEO_SUITE_LIVE_INDEXNOW_URL"), os.environ.get("SEO_SUITE_LIVE_INDEXNOW_KEY")
    if not url or not key:
        pytest.skip("set SEO_SUITE_LIVE_INDEXNOW_URL and SEO_SUITE_LIVE_INDEXNOW_KEY")
    from urllib.parse import urlsplit

    result = post_urls(urlsplit(url).netloc, [url], config=parse({"KEY": key}))
    assert result.ok, json.dumps({"status": result.status, "error": result.error})


# -- review fixes ----------------------------------------------------------------------------------------
class TestHardening:
    @pytest.mark.parametrize("value", ["²", "1e400", "Mon, 99 Foo 2026", "-5"])
    def test_odd_retry_after_is_ignored(self, value):
        assert parse_retry_after(value) is None

    def test_odd_retry_after_keeps_the_status(self, on):
        on.answers = [(429, {"Retry-After": "²"})]
        result = post_urls(HOST, [f"https://{HOST}/a/"])
        assert result.status == 429 and result.retry and result.retry_after is None

    def test_encoded_or_query_hidden_path_not_submittable(self, settings):
        settings.SEO_SUITE = {
            **settings.SEO_SUITE,
            "SITEMAPS": {"articles": PublishedSitemap, "secret": SecretSitemap},
            "SITEMAP_HIDDEN": {"secret_path": "k7f3q9x2m4p8r1t6w3z5", "sections": ["secret"]},
        }
        assert not is_submittable(f"https://{HOST}/%6B7f3q9x2m4p8r1t6w3z5/page/", HOST)
        assert not is_submittable(f"https://{HOST}/a/?next=/k7f3q9x2m4p8r1t6w3z5/", HOST)
        assert is_submittable(f"https://{HOST}/a/?next=/b/", HOST)

    @pytest.mark.parametrize(
        "tail",
        [
            "/%6B7f3q9x2m4p8r1t6w3z5/page/",  # path, single
            "/%256B7f3q9x2m4p8r1t6w3z5/page/",  # path, double
            "/K7F3Q9X2M4P8R1T6W3Z5/page/",  # path, upper case
            "/page?next=%2Fk7f3q9x2m4p8r1t6w3z5%2Fsitemap.xml",  # query, single
            "/page?next=%252Fk7f3q9x2m4p8r1t6w3z5%252Fsitemap.xml",  # query, double
            "/page?next=%2fK7F3q9x2m4p8r1t6w3z5%2Fsitemap.xml",  # query, mixed case
            "/page?next=%25%32%46k7f3q9x2m4p8r1t6w3z5",  # query, encoded escape
            "/page?next=k7f3q9x2m4p8r1t6w3z5",  # query, no slash before it
            "/page#%2Fk7f3q9x2m4p8r1t6w3z5%2F",  # fragment, single
            "/page#%252Fk7F3q9x2m4p8r1t6w3z5",  # fragment, double, mixed case
            "/page?q=a+%2Fk7f3q9x2m4p8r1t6w3z5",  # '+' form
            "/page?q=a%20%2Fk7f3q9x2m4p8r1t6w3z5",  # '%20' form
            "/page?u=https%3A%2F%2Fexample.com%2Fk7f3q9x2m4p8r1t6w3z5%2Fsitemap.xml",  # absolute URL in a query
            "/page?u=https://example.com/k7f3q9x2m4p8r1t6w3z5/sitemap.xml",
        ],
    )
    def test_hidden_path_never_submittable_in_any_encoding(self, settings, tail):
        settings.SEO_SUITE = {
            **settings.SEO_SUITE,
            "SITEMAPS": {"articles": PublishedSitemap, "secret": SecretSitemap},
            "SITEMAP_HIDDEN": {"secret_path": "k7f3q9x2m4p8r1t6w3z5", "sections": ["secret"]},
        }
        assert not is_submittable(f"https://{HOST}{tail}", HOST)

    @pytest.mark.parametrize("tail", ["/a/?q=b+c", "/a/?q=b%20c", "/a/?next=%2Fb%2F", "/a/#top"])
    def test_ordinary_encoded_urls_still_submittable(self, settings, tail):
        settings.SEO_SUITE = {
            **settings.SEO_SUITE,
            "SITEMAPS": {"articles": PublishedSitemap, "secret": SecretSitemap},
            "SITEMAP_HIDDEN": {"secret_path": "k7f3q9x2m4p8r1t6w3z5", "sections": ["secret"]},
        }
        assert is_submittable(f"https://{HOST}{tail}", HOST)

    def test_canonical_domain_is_the_only_own_host(self, on):
        from seo_suite.indexnow.building import own_hosts

        assert own_hosts() == {HOST}

    def test_https_where_django_42_would_say_http(self, on, monkeypatch):
        """Django 4.2's ``get_protocol()`` defaults to http; IndexNow asks for https unless ``protocol`` is set."""
        from django.contrib.sitemaps import Sitemap

        monkeypatch.setattr(Sitemap, "get_protocol", lambda self, protocol=None: self.protocol or protocol or "http")
        site = type("S", (), {"domain": HOST})()
        assert [url for _item, url in listed_urls(PublishedSitemap(), _articles("a"), site)] == [
            f"https://{HOST}/articles/a/"
        ]

    def test_pk_key_normalises(self):
        from seo_suite.indexnow.building import pk_key

        assert pk_key(Article, "05") == "5" and pk_key(Article, "x") is None

    def test_since_minutes_bounded(self, on):
        from django.core.management import CommandError

        with pytest.raises(CommandError):
            _command("submit", "--since-minutes", "10000000000000")

    def test_since_has_a_default_deadline(self, on, monkeypatch):
        from seo_suite.indexnow import submit

        for i in range(3):
            Article.objects.create(title=f"a{i}", slug=f"a{i}", updated_at=datetime.datetime.now(datetime.timezone.utc))
        monkeypatch.setattr(submit, "PK_CHUNK", 1)
        ticks = iter(range(0, 100_000, 400))
        monkeypatch.setattr(submit.time, "monotonic", lambda: next(ticks))
        command, _ = _command("submit", "--since-minutes", "5")
        assert command.exit_code == 2

    def test_broken_section_skipped(self, on, settings):
        class Broken(SeoSitemap):
            lastmod_field = "updated_at"

            def items(self):
                raise RuntimeError("broken")

        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": {"broken": Broken, "articles": PublishedSitemap}}
        Article.objects.create(title="a", slug="a", updated_at=datetime.datetime.now(datetime.timezone.utc))
        command, output = _command("submit", "--since-minutes", "5")
        assert on.urls == [f"https://{HOST}/articles/a/"] and "Skipped section broken" in output

    def test_dns_lookups_refused_in_tests(self):
        from tests.conftest import NetworkAccessInTests

        with pytest.raises(NetworkAccessInTests):
            socket.getaddrinfo("api.indexnow.org", 443)
