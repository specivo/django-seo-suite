"""Hidden sitemaps (``SEO_SUITE["SITEMAP_HIDDEN"]``): settings, views, cache, crawler check, checks, build."""

import logging
import socket
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.apps import apps as django_apps
from django.core.cache import cache as default_cache
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext

from seo_suite.checks import check_hidden_robots, check_hidden_sitemaps
from seo_suite.sitemaps import (
    crawlers,
    generate_secret_path,
    get_sitemap_classes,
    get_sitemaps,
    hidden_sitemaps,
    sitemap_sections,
)
from seo_suite.sitemaps.hidden import HiddenSitemapConverter, HiddenTarget, parse
from tests.testapp.models import Article, Event
from tests.testapp.sitemaps import ArticleSitemap

pytestmark = pytest.mark.django_db

HOST = "example.com" if django_apps.is_installed("django.contrib.sites") else "testserver"
NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
SECRET = "k7f3q9x2m4p8r1t6w3z5"
SECTIONS = {"articles": "tests.testapp.sitemaps.ArticleSitemap", "events": "tests.testapp.sitemaps.EventSitemap"}
NAMES = list(SECTIONS)


def _conf(settings, hidden=None, **extra):
    settings.SEO_SUITE = {"SITEMAPS": SECTIONS, "SITEMAP_HIDDEN": hidden or {}, **extra}


def _xml(response):
    assert response.status_code == 200, response.content
    return ET.fromstring(response.content)


def _locs(root):
    return [loc.text for loc in root.iterfind(".//sm:loc", NS)]


def _data():
    Article.objects.bulk_create([Article(title=f"A{i}", slug=f"a{i}") for i in range(3)])
    Event.objects.create(slug="e0")


@pytest.fixture
def hide_articles(settings):
    _conf(settings, {"secret_path": SECRET, "sections": ["articles"]})


@pytest.fixture(autouse=True)
def _clear_cache():
    yield
    default_cache.clear()


# --- settings ---------------------------------------------------------------------------


class TestParse:
    def test_off_by_default(self):
        config = parse({}, NAMES)
        assert not config.configured and not config.is_hidden("articles") and config.targets() == ()

    def test_defaults_hide_every_section(self):
        config = parse({"secret_path": SECRET}, NAMES)
        assert config.mounted and config.sections is None
        assert config.is_hidden("articles") and config.is_hidden("events")
        assert config.index_path == f"{SECRET}/sitemap.xml"
        assert dict(config.section_paths) == {
            "articles": f"{SECRET}/sitemap-articles.xml",
            "events": f"{SECRET}/sitemap-events.xml",
        }
        assert config.public_index is True and config.verify_crawlers == ()

    def test_one_leading_and_trailing_slash_dropped(self):
        assert parse({"secret_path": f"/{SECRET}/"}, NAMES).index_path == f"{SECRET}/sitemap.xml"

    def test_custom_file_names_and_folders(self):
        config = parse(
            {
                "secret_path": "",
                "sections": ["articles"],
                "index": "a1b2c3d4e5f6g7h8/sitemap-index.xml",
                "files": {"articles": "feeds/k7f3/p.xml"},
            },
            NAMES,
        )
        assert config.mounted
        assert config.index_path == "a1b2c3d4e5f6g7h8/sitemap-index.xml"
        assert config.section_paths["articles"] == "feeds/k7f3/p.xml"

    @pytest.mark.parametrize(
        "path",
        ["../etc", "a/../b", "a//b", ".hidden", "a/./b", "sec ret", "sec%2Fret", "sécret", "a?b", "//x", 5],
    )
    def test_bad_paths_mount_nothing(self, path):
        config = parse({"secret_path": path, "sections": ["articles"]}, NAMES)
        assert config.configured and not config.mounted and config.targets() == ()
        assert config.is_hidden("articles") and not config.is_hidden("events")
        assert config.problems

    @pytest.mark.parametrize("files", [{"articles": "a.txt"}, {"articles": ""}, {"nope": "x.xml"}, ["x.xml"]])
    def test_bad_files(self, files):
        assert not parse({"secret_path": SECRET, "files": files}, NAMES).mounted

    def test_public_path_refused(self):
        # With no folder, the default index name would be the public /sitemap.xml.
        assert not parse({"secret_path": ""}, NAMES).mounted
        assert not parse(
            {"secret_path": "", "index": "x1y2.xml", "files": {"articles": "sitemap-x.xml"}}, NAMES
        ).mounted

    def test_duplicate_paths_refused(self):
        assert not parse({"secret_path": SECRET, "files": {"articles": "sitemap.xml"}}, NAMES).mounted

    def test_not_a_dict_hides_everything(self):
        config = parse(["oops"], NAMES)
        assert config.is_hidden("articles") and config.is_hidden("events") and not config.mounted

    def test_bad_sections_hide_everything(self):
        config = parse({"secret_path": SECRET, "sections": "articles"}, NAMES)
        assert config.is_hidden("events") and not config.mounted

    @pytest.mark.parametrize(
        "extra",
        [
            {"unknown": 1},
            {"public_index": "no"},
            {"verify_crawlers": ["yahoo"]},
            {"verify_crawlers": "google"},
            {"client_ip_header": "X-Forwarded-For"},
            {"trusted_proxies": 0},
            {"trusted_proxies": True},
            {"sections": ["nope"]},
        ],
    )
    def test_bad_options_mount_nothing(self, extra):
        assert not parse({"secret_path": SECRET, **extra}, NAMES).mounted

    def test_verify_crawlers_values(self):
        assert parse({"secret_path": SECRET, "verify_crawlers": True}, NAMES).verify_crawlers == ("google", "bing")
        assert parse({"secret_path": SECRET, "verify_crawlers": ["bing"]}, NAMES).verify_crawlers == ("bing",)

    def test_path_from_environment(self):
        config = parse({"secret_path_env": "SECRET_VAR"}, NAMES, {"SECRET_VAR": SECRET})
        assert config.index_path == f"{SECRET}/sitemap.xml"

    def test_path_and_environment_together_refused(self):
        config = parse({"secret_path_env": "SECRET_VAR", "secret_path": SECRET}, NAMES, {"SECRET_VAR": SECRET})
        assert not config.mounted and config.problems

    @pytest.mark.parametrize("environ", [{}, {"SECRET_VAR": ""}])
    def test_missing_environment_variable_mounts_nothing(self, environ):
        config = parse({"secret_path_env": "SECRET_VAR", "sections": ["articles"]}, NAMES, environ)
        assert not config.mounted and config.is_hidden("articles")
        assert config.missing_env == "SECRET_VAR" and not config.problems

    def test_hashable(self):
        assert hash(parse({"secret_path": SECRET}, NAMES))

    def test_problems_never_hold_the_secret(self):
        secret = "s3cr3t value/../x"
        config = parse({"secret_path": secret, "files": {"articles": secret + ".xml"}}, NAMES)
        assert config.problems and not any("s3cr3t" in problem for problem in config.problems)

    def test_reads_environment_at_runtime(self, settings, monkeypatch):
        monkeypatch.setenv("SEO_TEST_SITEMAP_SECRET", SECRET)
        _conf(settings, {"secret_path_env": "SEO_TEST_SITEMAP_SECRET"})
        assert hidden_sitemaps().index_path == f"{SECRET}/sitemap.xml"
        monkeypatch.setenv("SEO_TEST_SITEMAP_SECRET", "z9y8x7w6v5u4t3s2r1q0")
        assert hidden_sitemaps().index_path == "z9y8x7w6v5u4t3s2r1q0/sitemap.xml"

    def test_problem_logged_once_without_the_secret(self, settings, caplog):
        _conf(settings, {"secret_path": "../" + SECRET})
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            hidden_sitemaps()
            hidden_sitemaps()
        assert caplog.text.count("SITEMAP_HIDDEN") == 1 and SECRET not in caplog.text


class TestSecret:
    def test_generated(self):
        value = generate_secret_path()
        assert len(value) == 24 and value.isalnum() and value == value.lower()
        assert generate_secret_path() != value
        assert parse({"secret_path": value}, NAMES).mounted

    @pytest.mark.parametrize("length", [15, 129, True, "20"])
    def test_bad_length(self, length):
        with pytest.raises(ValueError):
            generate_secret_path(length)

    def test_command(self, capsys):
        call_command("seo_sitemap", "secret", "--length", "32")
        value = capsys.readouterr().out.strip()
        assert len(value) == 32 and value.isalnum()


class TestConverter:
    def test_matches_only_mounted_paths(self, hide_articles):
        converter = HiddenSitemapConverter()
        assert converter.to_python(f"{SECRET}/sitemap.xml") == HiddenTarget(f"{SECRET}/sitemap.xml")
        assert converter.to_python(f"{SECRET}/sitemap-articles.xml").section == "articles"
        for other in (
            f"{SECRET}/sitemap-events.xml",
            f"{SECRET}/x.xml",
            "sitemap.xml",
            f"{SECRET.upper()}/sitemap.xml",
        ):
            with pytest.raises(ValueError):
                converter.to_python(other)
        assert converter.to_url(HiddenTarget("a/b.xml")) == "a/b.xml"


# --- discovery ----------------------------------------------------------------------------


class TestDiscovery:
    def test_hidden_flag_and_filters(self, hide_articles):
        assert [(s.name, s.hidden) for s in sitemap_sections()] == [("articles", True), ("events", False)]
        assert list(get_sitemaps()) == ["events"]
        assert list(get_sitemap_classes()) == ["events"]
        assert list(get_sitemaps(include_hidden=True)) == ["articles", "events"]
        assert list(get_sitemap_classes(include_hidden=True)) == ["articles", "events"]

    def test_exported(self):
        from seo_suite import extension

        assert extension.hidden_sitemaps is hidden_sitemaps
        assert "HiddenSitemaps" in extension.__all__


# --- views --------------------------------------------------------------------------------


class TestViews:
    def test_public_index_leaves_hidden_sections_out(self, client, hide_articles):
        _data()
        assert _locs(_xml(client.get("/sitemap.xml"))) == [f"http://{HOST}/sitemap-events.xml"]

    def test_hidden_section_not_served_publicly(self, client, hide_articles):
        _data()
        assert client.get("/sitemap-articles.xml").status_code == 404
        assert client.get("/h1dd3n/sitemap-articles.xml").status_code == 404
        assert client.get("/sitemap-events.xml").status_code == 200

    def test_hidden_index_and_page(self, client, hide_articles):
        _data()
        response = client.get(f"/{SECRET}/sitemap.xml")
        assert response["X-Robots-Tag"] == "noindex"
        assert "Cache-Control" not in response
        assert _locs(_xml(response)) == [f"http://{HOST}/{SECRET}/sitemap-articles.xml"]
        page = client.get(f"/{SECRET}/sitemap-articles.xml")
        assert page["X-Robots-Tag"] == "noindex"
        assert _locs(_xml(page)) == [f"http://{HOST}/articles/a{i}/" for i in range(3)]

    def test_pagination_stays_under_the_folder(self, client, hide_articles):
        _data()
        ArticleSitemap.limit = 2
        try:
            locs = _locs(_xml(client.get(f"/{SECRET}/sitemap.xml")))
            assert locs == [
                f"http://{HOST}/{SECRET}/sitemap-articles.xml",
                f"http://{HOST}/{SECRET}/sitemap-articles.xml?p=2",
            ]
            assert _locs(_xml(client.get(f"/{SECRET}/sitemap-articles.xml?p=2"))) == [f"http://{HOST}/articles/a2/"]
            assert client.get(f"/{SECRET}/sitemap-articles.xml?p=3").status_code == 404
        finally:
            del ArticleSitemap.limit

    @pytest.mark.parametrize("query", ["?p=0", "?p=x", "?p=99999999"])
    def test_bad_page_names_nothing(self, client, hide_articles, settings, query):
        settings.DEBUG = True
        _data()
        response = client.get(f"/{SECRET}/sitemap-articles.xml{query}")
        # The DEBUG page repeats the requested URL, but the exception message names nothing.
        assert response.status_code == 404 and b"No page" not in response.content
        assert b"in section" not in response.content

    def test_custom_paths(self, client, settings):
        _conf(
            settings,
            {
                "secret_path": "",
                "sections": ["articles"],
                "index": "a1b2c3d4e5f6g7h8/sitemap-index.xml",
                "files": {"articles": "feeds/k7f3q9/p.xml"},
            },
        )
        _data()
        locs = _locs(_xml(client.get("/a1b2c3d4e5f6g7h8/sitemap-index.xml")))
        assert locs == [f"http://{HOST}/feeds/k7f3q9/p.xml"]
        assert len(_locs(_xml(client.get("/feeds/k7f3q9/p.xml")))) == 3

    def test_every_section_hidden_by_default(self, client, settings):
        _conf(settings, {"secret_path": SECRET})
        _data()
        assert _locs(_xml(client.get("/sitemap.xml"))) == []
        assert len(_locs(_xml(client.get(f"/{SECRET}/sitemap.xml")))) == 2

    def test_public_index_switched_off(self, client, settings):
        _conf(settings, {"secret_path": SECRET, "public_index": False})
        assert client.get("/sitemap.xml").status_code == 404
        assert client.get(f"/{SECRET}/sitemap.xml").status_code == 200

    @pytest.mark.parametrize("path", [f"/{SECRET}/", f"/{SECRET}/other.xml", f"/{SECRET}/sitemap-events.xml"])
    def test_nothing_else_under_the_folder(self, client, hide_articles, path):
        assert client.get(path).status_code == 404

    def test_debug_404_does_not_print_the_secret(self, client, hide_articles, settings):
        settings.DEBUG = True
        response = client.get("/nothing-here.xml")
        assert response.status_code == 404 and SECRET.encode() not in response.content

    def test_broken_configuration_fails_closed(self, client, settings):
        _conf(settings, {"secret_path": "../x", "sections": ["articles"]})
        _data()
        assert client.get("/../x/sitemap.xml").status_code == 404
        assert _locs(_xml(client.get("/sitemap.xml"))) == [f"http://{HOST}/sitemap-events.xml"]
        assert client.get("/sitemap-articles.xml").status_code == 404

    def test_broken_hidden_section(self, client, settings):
        settings.SEO_SUITE = {
            "SITEMAPS": {**SECTIONS, "broken": "no.such.Sitemap"},
            "SITEMAP_HIDDEN": {"secret_path": SECRET, "sections": ["articles", "broken"]},
        }
        _data()
        assert _locs(_xml(client.get(f"/{SECRET}/sitemap.xml"))) == [f"http://{HOST}/{SECRET}/sitemap-articles.xml"]
        assert client.get(f"/{SECRET}/sitemap-broken.xml").status_code == 404
        assert client.get("/sitemap-broken.xml").status_code == 404

    def test_urls_module_imports_twice_without_warnings(self):
        import importlib
        import warnings

        import seo_suite.sitemaps.urls as urls_module

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            importlib.reload(urls_module)

    def test_under_an_include_prefix(self, client, hide_articles):
        _data()
        locs = _locs(_xml(client.get(f"/h1dd3n/{SECRET}/sitemap.xml")))
        assert locs == [f"http://{HOST}/h1dd3n/{SECRET}/sitemap-articles.xml"]

    def test_guard_empties_hidden_sitemaps(self, client, settings):
        _conf(settings, {"secret_path": SECRET, "sections": ["articles"]}, INDEXING_GUARD=True)
        _data()
        assert _locs(_xml(client.get(f"/{SECRET}/sitemap.xml"))) == []
        assert _locs(_xml(client.get(f"/{SECRET}/sitemap-articles.xml"))) == []

    def test_robots_txt_does_not_list_hidden(self, client, hide_articles):
        body = client.get("/robots.txt").content.decode()
        assert SECRET not in body


class TestCache:
    @pytest.fixture
    def cached(self, settings):
        _conf(settings, {"secret_path": SECRET, "sections": ["articles"]}, SITEMAP_CACHE_TTL=300)

    def test_hidden_and_public_responses_stay_apart(self, client, cached):
        _data()
        for _round in range(2):
            public = _locs(_xml(client.get("/sitemap.xml")))
            hidden = _locs(_xml(client.get(f"/{SECRET}/sitemap.xml")))
            assert public == [f"http://{HOST}/sitemap-events.xml"]
            assert hidden == [f"http://{HOST}/{SECRET}/sitemap-articles.xml"]

    def test_public_index_cached_before_hiding_never_lists_it(self, client, settings):
        _conf(settings, {}, SITEMAP_CACHE_TTL=300)
        _data()
        assert len(_locs(_xml(client.get("/sitemap.xml")))) == 2
        _conf(settings, {"secret_path": SECRET, "sections": ["articles"]}, SITEMAP_CACHE_TTL=300)
        assert _locs(_xml(client.get("/sitemap.xml"))) == [f"http://{HOST}/sitemap-events.xml"]

    def test_keys_differ_and_hold_no_secret(self, client, cached, monkeypatch):
        from seo_suite.sitemaps import cache as sitemap_cache

        keys = []
        real_put = sitemap_cache.put
        monkeypatch.setattr(sitemap_cache, "put", lambda key, value: (keys.append(key), real_put(key, value)))
        _data()
        client.get("/sitemap.xml")
        client.get("/sitemap-events.xml")
        public = set(keys)
        keys.clear()
        client.get(f"/{SECRET}/sitemap.xml")
        client.get(f"/{SECRET}/sitemap-articles.xml")
        hidden = set(keys)
        assert public and hidden and not public & hidden
        assert not any(SECRET in key for key in public | hidden)

    def test_hidden_section_change_expires_cache(self, cached):
        from seo_suite.sitemaps import cache as sitemap_cache

        assert Article in sitemap_cache.connected_models()


class TestRequestCost:
    @pytest.mark.parametrize("url", ["/en/about/", "/missing/", "/missing.xml"])
    def test_no_queries_added_to_other_pages(self, client, settings, url):
        def count(hidden):
            _conf(settings, hidden)
            client.get(url)
            with CaptureQueriesContext(connection) as ctx:
                client.get(url)
            return len(ctx.captured_queries)

        assert count({}) == count({"secret_path": SECRET, "sections": ["articles"]})

    def test_hidden_costs_what_public_costs(self, client, settings):
        _data()

        def count(url, hidden):
            _conf(settings, hidden)
            client.get(url)  # warm-up (the Site cache of django.contrib.sites)
            with CaptureQueriesContext(connection) as ctx:
                assert client.get(url).status_code == 200
            return len(ctx.captured_queries)

        assert count(f"/{SECRET}/sitemap.xml", {"secret_path": SECRET}) == count("/sitemap.xml", {})
        assert count(f"/{SECRET}/sitemap-articles.xml", {"secret_path": SECRET}) == count("/sitemap-articles.xml", {})


# --- verified crawlers -------------------------------------------------------------------------


class _Dns:
    """Fake ``socket.gethostbyaddr`` / ``getaddrinfo``."""

    def __init__(self, ptr=None, forward=None, error=None, delay=None):
        self.ptr, self.forward, self.error, self.delay = ptr or {}, forward or {}, error, delay
        self.calls = 0

    def gethostbyaddr(self, ip):
        self.calls += 1
        if self.delay is not None:
            self.delay.wait(5)
        if self.error or ip not in self.ptr:
            raise socket.herror(1, "Unknown host")
        return self.ptr[ip], [], [ip]

    def getaddrinfo(self, host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in self.forward.get(host, [])]


GOOGLE_IP, GOOGLE_HOST = "66.249.66.1", "crawl-66-249-66-1.googlebot.com"
BING_IP, BING_HOST = "157.55.39.1", "msnbot-157-55-39-1.search.msn.com."


@pytest.fixture
def dns(monkeypatch):
    fake = _Dns(
        ptr={
            GOOGLE_IP: GOOGLE_HOST,
            BING_IP: BING_HOST,
            "10.0.0.9": "crawl-10-0-0-9.googlebot.com.evil.example",
            "34.1.2.3": "3.2.1.34.bc.googleusercontent.com",
            "66.102.8.1": "google-proxy-66-102-8-1.google.com",
            "203.0.113.7": "crawl-1.googlebot.com",
        },
        forward={
            GOOGLE_HOST: [GOOGLE_IP],
            BING_HOST.rstrip("."): [BING_IP],
            "3.2.1.34.bc.googleusercontent.com": ["34.1.2.3"],
            "google-proxy-66-102-8-1.google.com": ["66.102.8.1"],
            "crawl-1.googlebot.com": ["66.249.66.2"],  # forward lookup does not confirm
        },
    )
    monkeypatch.setattr(socket, "gethostbyaddr", fake.gethostbyaddr)
    monkeypatch.setattr(socket, "getaddrinfo", fake.getaddrinfo)
    return fake


@pytest.fixture
def verify(settings):
    _conf(settings, {"secret_path": SECRET, "sections": ["articles"], "verify_crawlers": True})


#: Claims both crawlers, so the User-Agent pre-filter lets every engine's lookup run.
CRAWLER_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; bingbot/2.0)"


class TestCrawlers:
    @pytest.fixture(autouse=True)
    def _crawler_agent(self, client):
        client.defaults["HTTP_USER_AGENT"] = CRAWLER_UA

    @pytest.fixture(autouse=True)
    def _own_dns_pool(self, _clear_cache, monkeypatch):
        """A DNS pool per test, drained before the fake resolver and the cache are reset.

        A test whose lookup times out leaves the worker running after the response.
        Without the drain it finished after the test: with the real resolver (the
        monkeypatch undone) it verified the real Googlebot host and stored "verified"
        for ``GOOGLE_IP`` after the cache was cleared, so a later test was served from
        that entry. Depending on ``_clear_cache`` and ``monkeypatch`` makes this
        teardown run first.
        """
        pool = ThreadPoolExecutor(max_workers=crawlers.MAX_LOOKUPS, thread_name_prefix="test_dns")
        monkeypatch.setattr(crawlers, "_executor", pool)
        yield
        pool.shutdown(wait=True)  # also waits for the done callbacks (the late store)

    @pytest.mark.parametrize("ip", [GOOGLE_IP, BING_IP])
    def test_verified_crawler_served(self, client, dns, verify, ip):
        response = client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=ip)
        assert response.status_code == 200
        assert "private" in response["Cache-Control"] and "no-store" in response["Cache-Control"]

    @pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.9", "34.1.2.3", "203.0.113.7", "66.102.8.1"])
    def test_others_get_the_ordinary_404(self, client, dns, verify, ip):
        response = client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=ip)
        assert response.status_code == 404
        assert "no-store" in response["Cache-Control"]
        assert response.content == client.get("/no-such-page/").content

    def test_user_agent_must_claim_the_crawler(self, client, dns, settings):
        _conf(settings, {"secret_path": SECRET, "verify_crawlers": True})
        url = f"/{SECRET}/sitemap.xml"
        assert client.get(url, REMOTE_ADDR=GOOGLE_IP, HTTP_USER_AGENT="Mozilla/5.0").status_code == 404
        assert client.get(url, REMOTE_ADDR=GOOGLE_IP, HTTP_USER_AGENT="bingbot/2.0").status_code == 404
        assert dns.calls == 1  # only the bingbot claim was looked up (and refused: a Google host)
        assert client.get(url, REMOTE_ADDR=GOOGLE_IP, HTTP_USER_AGENT="Googlebot/2.1").status_code == 200

    def test_ipv4_mapped_address(self, client, dns, verify):
        assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=f"::ffff:{GOOGLE_IP}").status_code == 200

    def test_engine_list(self, client, dns, settings):
        _conf(settings, {"secret_path": SECRET, "verify_crawlers": ["bing"]})
        assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=GOOGLE_IP).status_code == 404
        assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=BING_IP).status_code == 200

    def test_result_cached_per_ip(self, client, dns, verify):
        for _ in range(3):
            assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=GOOGLE_IP).status_code == 200
            assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR="127.0.0.1").status_code == 404
        assert dns.calls == 2

    def test_dns_error_refuses(self, client, dns, verify):
        dns.error = True
        assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=GOOGLE_IP).status_code == 404

    def test_timeout_refuses(self, client, dns, verify, monkeypatch):
        release = threading.Event()
        dns.delay = release
        monkeypatch.setattr(crawlers, "DNS_TIMEOUT", 0.05)
        try:
            assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=GOOGLE_IP).status_code == 404
        finally:
            release.set()

    def test_late_answer_is_kept_and_slot_returned(self, client, dns, verify, monkeypatch):
        release = threading.Event()
        dns.delay = release
        monkeypatch.setattr(crawlers, "DNS_TIMEOUT", 0.05)
        slots = threading.BoundedSemaphore(crawlers.MAX_LOOKUPS)
        monkeypatch.setattr(crawlers, "_slots", slots)
        assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=GOOGLE_IP).status_code == 404
        release.set()
        for _ in range(200):  # the worker finishes and stores its answer
            if default_cache.get(crawlers._key(GOOGLE_IP, ("google", "bing"))) == "1":
                break
            threading.Event().wait(0.01)
        assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=GOOGLE_IP).status_code == 200
        assert dns.calls == 1
        assert all(slots.acquire(blocking=False) for _ in range(crawlers.MAX_LOOKUPS))

    def test_fork_reset(self, monkeypatch):
        monkeypatch.setattr(crawlers, "_executor", object())
        crawlers._reset_after_fork()
        assert crawlers._executor is None
        assert all(crawlers._slots.acquire(blocking=False) for _ in range(crawlers.MAX_LOOKUPS))
        crawlers._reset_after_fork()

    def test_busy_workers_refuse_without_lookup(self, client, dns, verify, monkeypatch):
        slots = threading.BoundedSemaphore(1)
        slots.acquire()
        monkeypatch.setattr(crawlers, "_slots", slots)
        assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=GOOGLE_IP).status_code == 404
        assert dns.calls == 0

    def test_cache_down_still_verifies(self, client, dns, verify, monkeypatch):
        monkeypatch.setattr(crawlers, "_safe_get", lambda *a: None)
        monkeypatch.setattr(crawlers, "_safe_set", lambda *a: None)
        assert client.get(f"/{SECRET}/sitemap.xml", REMOTE_ADDR=GOOGLE_IP).status_code == 200

    def test_forwarded_header_cannot_be_spoofed(self, client, dns, settings):
        _conf(settings, {"secret_path": SECRET, "verify_crawlers": True, "client_ip_header": "HTTP_X_FORWARDED_FOR"})
        url = f"/{SECRET}/sitemap.xml"
        # The proxy appends the real client: a value the client sent in front is ignored.
        assert client.get(url, HTTP_X_FORWARDED_FOR=f"{GOOGLE_IP}, 127.0.0.1").status_code == 404
        assert client.get(url, HTTP_X_FORWARDED_FOR=f"127.0.0.1, {GOOGLE_IP}").status_code == 200
        # Without the header setting, REMOTE_ADDR wins and the header is ignored.
        _conf(settings, {"secret_path": SECRET, "verify_crawlers": True})
        assert client.get(url, HTTP_X_FORWARDED_FOR=GOOGLE_IP, REMOTE_ADDR="127.0.0.1").status_code == 404

    def test_client_ip_sources(self):
        rf = RequestFactory()
        request = rf.get("/", REMOTE_ADDR="2001:db8::1", HTTP_X_REAL_IP="nonsense", HTTP_X_FF="1.1.1.1, 2.2.2.2")
        assert crawlers.client_ip(request) == "2001:db8::1"
        assert crawlers.client_ip(request, "HTTP_X_REAL_IP") is None
        assert crawlers.client_ip(request, "HTTP_X_FF", 2) == "1.1.1.1"
        assert crawlers.client_ip(request, "HTTP_X_FF", 3) is None
        assert crawlers.client_ip(rf.get("/", REMOTE_ADDR="fe80::1%eth0")) is None

    def test_host_suffixes(self):
        assert crawlers.host_allowed("crawl-1.googlebot.com.", ["google"])
        assert crawlers.host_allowed("geo-crawl-1.geo.googlebot.com", ["google"])
        assert not crawlers.host_allowed("rate-limited-proxy-1.google.com", ["google"])
        assert not crawlers.host_allowed("google-proxy-1.google.com", ["google"])
        assert not crawlers.host_allowed("x.gae.googleusercontent.com", ["google"])
        assert not crawlers.host_allowed("evilgooglebot.com", ["google"])
        assert not crawlers.host_allowed("googlebot.com.evil.example", ["google"])
        assert not crawlers.host_allowed("msnbot-1.search.msn.com", ["google"])


# --- checks -------------------------------------------------------------------------------


def _ids(messages):
    return sorted(message.id for message in messages)


class TestChecks:
    def test_valid_configuration_is_silent(self, hide_articles):
        assert check_hidden_sitemaps() == [] and check_hidden_robots() == []

    def test_off_is_silent(self, settings):
        _conf(settings, {}, ROBOTS_SITEMAP_URLS=["/sitemap.xml"])
        assert check_hidden_sitemaps() == [] and check_hidden_robots() == []

    def test_e046_without_the_secret(self, settings):
        _conf(settings, {"secret_path": SECRET + "/../x"})
        messages = check_hidden_sitemaps()
        assert _ids(messages) == ["seo_suite.E046"]
        assert SECRET not in str(messages[0].msg)

    @pytest.mark.parametrize(
        "url",
        [f"/{SECRET}/sitemap.xml", f"https://example.com/{SECRET}/sitemap-articles.xml", f"/{SECRET}/"],
    )
    def test_e047_robots_lists_hidden(self, settings, url):
        _conf(settings, {"secret_path": SECRET, "sections": ["articles"]}, ROBOTS_SITEMAP_URLS=["/sitemap.xml", url])
        messages = check_hidden_robots()
        assert _ids(messages) == ["seo_suite.E047"] and SECRET not in messages[0].msg

    def test_e047_custom_file_without_folder(self, settings):
        _conf(
            settings,
            {
                "secret_path": "",
                "sections": ["articles"],
                "index": "a1b2c3d4e5f6g7h8i9.xml",
                "files": {"articles": "q1w2.xml"},
            },
            ROBOTS_SITEMAP_URLS=["https://example.com/a1b2c3d4e5f6g7h8i9.xml"],
        )
        assert _ids(check_hidden_robots()) == ["seo_suite.E047"]

    @pytest.mark.parametrize(
        "hidden",
        [
            {"secret_path": "sitemaps"},
            {"secret_path": "feeds/k7f3q9"},
            {"secret_path": "aaaaaaaaaaaaaaaaaaaa"},
            {"secret_path": "", "index": "articles-sitemap-index-xml.xml", "files": {"articles": "x9.xml"}},
        ],
    )
    def test_w046_guessable(self, settings, hidden):
        _conf(settings, {**hidden, "sections": ["articles"]})
        messages = check_hidden_sitemaps()
        assert "seo_suite.W046" in _ids(messages)
        assert not any(hidden["secret_path"] and hidden["secret_path"] in str(m.msg) for m in messages)

    def test_w049_missing_variable_is_only_a_warning(self, settings, monkeypatch):
        monkeypatch.delenv("SEO_TEST_SITEMAP_SECRET", raising=False)
        _conf(settings, {"secret_path_env": "SEO_TEST_SITEMAP_SECRET"})
        assert _ids(check_hidden_sitemaps()) == ["seo_suite.W049"]

    def test_w046_once_for_a_weak_folder(self, settings):
        _conf(settings, {"secret_path": "feeds/k7f3"})
        assert _ids(check_hidden_sitemaps()) == ["seo_suite.W046"]

    def test_w047_public_index_off_with_public_sections(self, settings):
        _conf(settings, {"secret_path": SECRET, "sections": ["articles"], "public_index": False})
        assert _ids(check_hidden_sitemaps()) == ["seo_suite.W047"]

    def test_w048_section_outside_the_index_folder(self, settings):
        _conf(
            settings,
            {
                "secret_path": "",
                "sections": ["articles"],
                "index": "a1b2c3d4e5f6g7h8/sitemap-index.xml",
                "files": {"articles": "q9w8e7r6t5y4u3i2/products.xml"},
            },
        )
        assert _ids(check_hidden_sitemaps()) == ["seo_suite.W048"]
        _conf(settings, {"secret_path": SECRET, "files": {"articles": "deeper/articles.xml"}})
        assert check_hidden_sitemaps() == []

    def test_registered(self):
        from seo_suite.checks import ALL_CHECKS

        assert check_hidden_sitemaps in ALL_CHECKS and check_hidden_robots in ALL_CHECKS


# --- static build -------------------------------------------------------------------------


def _build(*args):
    from seo_suite.management.commands.seo_sitemap import Command

    command = Command()
    call_command(command, "build", *map(str, args), verbosity=0)
    return command.exit_code


class TestBuild:
    def test_public_build_leaves_hidden_out_and_removes_their_files(self, hide_articles, tmp_path):
        _data()
        stale = tmp_path / "sitemap-articles-1.xml"
        stale.write_text("<urlset/>")
        assert _build("--output", tmp_path, "--base-url", "https://example.com/") == 0
        assert not stale.exists()
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            ".seo_suite_sitemaps",
            "sitemap-events-1.xml",
            "sitemap.xml",
        ]
        assert "articles" not in (tmp_path / "sitemap.xml").read_text()

    def test_hidden_build(self, hide_articles, tmp_path):
        _data()
        (tmp_path / ".seo_suite_sitemaps").write_text("hidden")
        (tmp_path / "sitemap-events-1.xml").write_text("<urlset/>")  # public again: removed
        base = f"https://example.com/{SECRET}/"
        assert _build("--output", tmp_path, "--base-url", base, "--hidden") == 0
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            ".seo_suite_sitemaps",
            "sitemap-articles-1.xml",
            "sitemap.xml",
        ]
        root = ET.parse(tmp_path / "sitemap.xml").getroot()
        assert _locs(root) == [f"{base}sitemap-articles-1.xml"]

    def test_kinds_never_share_a_directory(self, hide_articles, tmp_path):
        _data()
        public, hidden = tmp_path / "public", tmp_path / "hidden"
        assert _build("--output", public, "--base-url", "https://example.com/") == 0
        before = sorted(p.name for p in public.iterdir())
        assert _build("--output", public, "--base-url", f"https://example.com/{SECRET}/", "--hidden") == 1
        assert sorted(p.name for p in public.iterdir()) == before
        assert SECRET not in (public / "sitemap.xml").read_text()
        assert _build("--output", hidden, "--base-url", f"https://example.com/{SECRET}/", "--hidden") == 0
        assert _build("--output", hidden, "--base-url", "https://example.com/") == 1
        assert (hidden / "sitemap-articles-1.xml").exists()

    def test_hidden_build_refuses_an_unmarked_public_directory(self, hide_articles, tmp_path):
        (tmp_path / "sitemap.xml").write_text("<sitemapindex/>")
        assert _build("--output", tmp_path, "--base-url", f"https://example.com/{SECRET}/", "--hidden") == 1

    def test_public_build_with_every_section_hidden(self, settings, tmp_path):
        _data()
        _conf(settings, {})
        assert _build("--output", tmp_path, "--base-url", "https://example.com/") == 0
        _conf(settings, {"secret_path": SECRET})
        assert _build("--output", tmp_path, "--base-url", "https://example.com/") == 0
        assert sorted(p.name for p in tmp_path.iterdir()) == [".seo_suite_sitemaps", "sitemap.xml"]
        assert _locs(ET.parse(tmp_path / "sitemap.xml").getroot()) == []
        _conf(settings, {"secret_path": SECRET, "public_index": False})
        assert _build("--output", tmp_path, "--base-url", "https://example.com/") == 0
        assert sorted(p.name for p in tmp_path.iterdir()) == [".seo_suite_sitemaps"]

    def test_broken_hidden_section_files_removed(self, settings, tmp_path):
        settings.SEO_SUITE = {
            "SITEMAPS": {**SECTIONS, "broken": "no.such.Sitemap"},
            "SITEMAP_HIDDEN": {"secret_path": SECRET, "sections": ["broken"]},
        }
        _data()
        (tmp_path / "sitemap-broken-1.xml").write_text("<urlset/>")
        assert _build("--output", tmp_path, "--base-url", "https://example.com/") == 0
        assert not (tmp_path / "sitemap-broken-1.xml").exists()

    @pytest.mark.parametrize("base", ["https://example.com/", "https://example.com/other/"])
    def test_hidden_build_needs_the_secret_folder(self, hide_articles, tmp_path, base):
        assert _build("--output", tmp_path, "--base-url", base, "--hidden") == 1

    def test_hidden_build_refuses_a_broken_setting(self, settings, tmp_path):
        _conf(settings, {"secret_path": "../x"})
        assert _build("--output", tmp_path, "--base-url", "https://example.com/x/", "--hidden") == 1

    def test_unreadable_marker(self, hide_articles, tmp_path):
        (tmp_path / ".seo_suite_sitemaps").write_bytes(b"\xff\xfe")
        assert _build("--output", tmp_path, "--base-url", "https://example.com/") == 1

    def test_hidden_build_needs_base_url(self, hide_articles, tmp_path):
        assert _build("--output", tmp_path, "--hidden") == 1
        assert not any(tmp_path.iterdir())

    def test_hidden_build_prints_no_secret(self, hide_articles, tmp_path, capsys):
        _data()
        folder = tmp_path / SECRET
        call_command(
            "seo_sitemap", "build", "--output", str(folder), "--base-url", f"https://e.com/{SECRET}/", "--hidden"
        )
        captured = capsys.readouterr()
        assert SECRET not in captured.out + captured.err

    def test_hidden_build_bad_base_url_not_echoed(self, hide_articles, tmp_path, capsys):
        from seo_suite.management.commands.seo_sitemap import Command

        command = Command()
        call_command(command, "build", "--output", str(tmp_path), "--base-url", f"ftp://{SECRET}", "--hidden")
        assert command.exit_code == 1
        captured = capsys.readouterr()
        assert SECRET not in captured.out + captured.err


# --- robots.txt admin -------------------------------------------------------------------------


class TestRobotsAdminForm:
    def _form(self, content):
        from seo_suite.admin_presets import RobotsTxtAddForm

        return RobotsTxtAddForm(data={"label": "", "site_id": "", "content": content, "note": ""})

    @pytest.mark.parametrize(
        "line",
        [
            f"Sitemap: https://example.com/{SECRET}/sitemap.xml",
            f"Disallow: /{SECRET}/",
            f"Disallow: /{SECRET}",
            f"Sitemap: https://example.com/%{ord(SECRET[0]):X}{SECRET[1:]}/sitemap.xml",
        ],
    )
    def test_refuses_a_hidden_path(self, hide_articles, line):
        form = self._form(f"User-agent: *\n{line}\n")
        assert not form.is_valid() and "content" in form.errors
        assert SECRET not in str(form.errors)

    def test_other_content_accepted(self, hide_articles):
        assert self._form(
            f"User-agent: *\nDisallow: /{SECRET}x/\nSitemap: https://example.com/sitemap.xml\n"
        ).is_valid()

    def test_without_hidden_sitemaps(self, settings):
        _conf(settings, {})
        assert self._form(f"User-agent: *\nDisallow: /{SECRET}/\n").is_valid()


def test_error_reports_mask_the_secret(hide_articles):
    from django.views.debug import SafeExceptionReporterFilter

    shown = SafeExceptionReporterFilter().get_safe_settings()["SEO_SUITE"]["SITEMAP_HIDDEN"]
    assert SECRET not in str(shown)


# --- shared decoding rules (reveals_hidden: robots.txt form, E047, IndexNow) ---
@pytest.mark.parametrize(
    "line",
    [
        f"Disallow: /%25{ord(SECRET[0]):X}{SECRET[1:]}/",  # double-encoded
        f"Disallow: /{SECRET.upper()}/",  # another case
        f"Sitemap: https://example.com/page?u=%2F{SECRET}%2Fsitemap.xml",  # encoded, in a query
    ],
)
def test_robots_form_refuses_any_encoding_of_a_hidden_path(hide_articles, line):
    form = TestRobotsAdminForm()._form(f"User-agent: *\n{line}\n")
    assert not form.is_valid() and "content" in form.errors
