"""Hidden sitemaps never appear in robots.txt: served lines, cached bodies, the admin, and checks W037/W038."""

import logging

import pytest
from django.core.cache import cache as default_cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from seo_suite.checks import ALL_CHECKS
from seo_suite.models import RobotsTxt, without_hidden_sitemaps
from seo_suite.sitemaps import hidden
from seo_suite.sitemaps.hidden import hidden_sitemap_lines, hidden_sitemaps, strip_hidden_sitemap_lines
from seo_suite.sitemaps.robots_checks import check_hidden_sitemap_lines, check_robots_public_index

pytestmark = pytest.mark.django_db

SECRET = "k7f3q9x2m4p8r1t6w3z5"
SECTIONS = {"articles": "tests.testapp.sitemaps.ArticleSitemap", "events": "tests.testapp.sitemaps.EventSitemap"}
HIDDEN_LINE = f"Sitemap: https://example.com/{SECRET}/sitemap.xml"
PUBLIC_LINE = "Sitemap: https://example.com/sitemap.xml"
BODY = f"User-agent: *\nDisallow: /admin/\n\n{HIDDEN_LINE}\n{PUBLIC_LINE}\n"
KEPT = "User-agent: *\nDisallow: /admin/\n\n" + PUBLIC_LINE + "\n"


def _conf(settings, hidden_setting=None, **extra):
    settings.SEO_SUITE = {"SITEMAPS": SECTIONS, "SITEMAP_HIDDEN": hidden_setting or {}, **extra}


@pytest.fixture
def hide(settings):
    _conf(settings, {"secret_path": SECRET, "sections": ["articles"]})


@pytest.fixture(autouse=True)
def _clear_cache():
    yield
    default_cache.clear()


def _publish(content, site_id=None):
    version = RobotsTxt.objects.create(content=content, site_id=site_id)
    version.activate()
    return version


def _served(client):
    response = client.get("/robots.txt")
    assert response.status_code == 200
    return response.content.decode()


# --- which lines are dropped ---------------------------------------------------------------------


class TestFilter:
    @pytest.mark.parametrize(
        "line",
        [
            HIDDEN_LINE,
            f"sitemap: https://example.com/{SECRET}/sitemap.xml",
            f"SITEMAP :https://example.com/{SECRET}/sitemap-articles.xml",
            f"  Sitemap:\thttps://example.com/{SECRET}/sitemap.xml",
            f"Site-map: https://example.com/{SECRET}/sitemap.xml",
            f"Sitemap https://example.com/{SECRET}/sitemap.xml",  # no colon: Google's parser still reads it
            f"﻿Sitemap: https://example.com/{SECRET}/sitemap.xml",
            f"Sitemap: https://example.com/%{ord(SECRET[0]):X}{SECRET[1:]}/sitemap.xml",
            f"Sitemap: https://example.com/{SECRET.upper()}/sitemap.xml",
            f"Sitemap: https://example.com/{SECRET}/other.xml  # old",
            f"Sitemap: /{SECRET}/sitemap.xml",
            f"Sitemaps: https://example.com/{SECRET}/sitemap.xml",  # Google matches the key by prefix
            f"Sitemap-x: https://example.com/{SECRET}/sitemap.xml",
            f"\vSitemap: https://example.com/{SECRET}/sitemap.xml",
            f"\fSitemap: https://example.com/{SECRET}/sitemap.xml",
            f"\u00a0Sitemap: https://example.com/{SECRET}/sitemap.xml",
            f"# Sitemap: /{SECRET}/sitemap.xml",  # a comment: any line naming a hidden path goes
            f"Disallow: /{SECRET}/",
            f"Allow: /%{ord(SECRET[0]):X}{SECRET[1:].upper()}/",
            f"X-Unknown-Key: /{SECRET}/sitemap.xml",
        ],
    )
    def test_hidden_lines_are_dropped(self, hide, line):
        text = f"User-agent: *\n{line}\nDisallow:\n"
        assert strip_hidden_sitemap_lines(text) == "User-agent: *\nDisallow:\n"
        assert hidden_sitemap_lines(text) == [line + "\n"]

    @pytest.mark.parametrize(
        "line",
        [
            PUBLIC_LINE,
            f"Sitemap: https://example.com/{SECRET}x/sitemap.xml",  # another name
            f"# Sitemap: is documented at /{SECRET}x/",
            f"Disallow: /sitemaps/{SECRET}x",
        ],
    )
    def test_other_lines_are_kept(self, hide, line):
        text = f"User-agent: *\n{line}\n"
        assert strip_hidden_sitemap_lines(text) is text

    @pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
    def test_every_other_byte_is_kept(self, hide, ending):
        lines = ["User-agent: *", "Disallow: /x  ", "", HIDDEN_LINE, PUBLIC_LINE, "Allow: /"]
        text = ending.join(lines)  # no final line ending
        assert strip_hidden_sitemap_lines(text) == ending.join(line for line in lines if line != HIDDEN_LINE)

    def test_last_line_without_ending(self, hide):
        assert strip_hidden_sitemap_lines(f"User-agent: *\n{HIDDEN_LINE}") == "User-agent: *\n"

    def test_failure_drops_every_sitemap_line_and_logs(self, hide, monkeypatch, caplog):
        def broken(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(hidden, "reveals_hidden", broken)
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            assert strip_hidden_sitemap_lines(BODY) == "User-agent: *\nDisallow: /admin/\n\n"
        assert "could not check robots.txt for hidden sitemaps" in caplog.text


# --- install changes nothing (item 19) ------------------------------------------------------------


class TestNothingHidden:
    TEXTS = [
        BODY,
        BODY.replace("\n", "\r\n"),
        f"Sitemap: /{SECRET}/sitemap.xml",
        "﻿User-agent: *\r\nDisallow:\r\n",
        "",
    ]

    @pytest.mark.parametrize("text", TEXTS)
    def test_without_hidden_sitemaps_text_is_unchanged(self, settings, text):
        _conf(settings)
        assert without_hidden_sitemaps(text) is text

    def test_without_the_setting_at_all(self, settings):
        settings.SEO_SUITE = {}
        assert without_hidden_sitemaps(BODY) is BODY

    @pytest.mark.parametrize("text", [KEPT, KEPT.replace("\n", "\r\n"), "User-agent: *\nDisallow: /"])
    def test_hidden_sitemaps_but_no_hidden_line_is_unchanged(self, hide, text):
        assert without_hidden_sitemaps(text) is text

    def test_served_bytes_identical_without_hidden_sitemaps(self, settings, client, monkeypatch):
        _conf(settings, ROBOTS_SITEMAP_URLS=["/sitemap.xml", f"/{SECRET}/sitemap.xml"])
        _publish(BODY.replace("\n", "\r\n"))
        served = client.get("/robots.txt").content
        monkeypatch.setattr("seo_suite.views.without_hidden_sitemaps", lambda text: text)  # the 0.4.0 view
        assert served == client.get("/robots.txt").content
        assert SECRET.encode() in served

    def test_query_count_is_the_same_with_and_without(self, settings, client):
        _publish(BODY)
        counts = []
        for setting in ({}, {"secret_path": SECRET}):
            _conf(settings, setting)
            client.get("/robots.txt")  # warm the site lookup
            with CaptureQueriesContext(connection) as queries:
                client.get("/robots.txt")
            counts.append(len(queries))
        assert counts[0] == counts[1]


# --- what is served -------------------------------------------------------------------------------


class TestServed:
    def test_live_version_saved_before_hidden_sitemaps(self, settings, client):
        _conf(settings)
        _publish(BODY)  # saved while nothing was hidden: the add form accepted the line
        assert HIDDEN_LINE in _served(client)
        _conf(settings, {"secret_path": SECRET})
        assert _served(client) == KEPT

    def test_cached_body_is_filtered(self, settings, client):
        _conf(settings, ROBOTS_CACHE_TTL=300)
        _publish(BODY)
        assert HIDDEN_LINE in _served(client)  # the body is now cached with the line
        _conf(settings, {"secret_path": SECRET}, ROBOTS_CACHE_TTL=300)
        with CaptureQueriesContext(connection) as queries:
            served = _served(client)
        assert not any("seo_suite_robotstxt" in query["sql"] for query in queries)  # read from the cache
        assert served == KEPT

    def test_rolled_back_version(self, hide, client):
        old = RobotsTxt.objects.create(content=BODY)  # an old version, as stored before
        _publish("User-agent: *\nDisallow:\n")
        old.activate()
        assert SECRET not in _served(client)

    def test_fallback(self, settings, client):
        _conf(settings, {"secret_path": SECRET}, ROBOTS_TXT_FALLBACK=BODY)
        assert _served(client) == KEPT

    def test_robots_sitemap_urls_entry(self, settings, client):
        _conf(settings, {"secret_path": SECRET}, ROBOTS_SITEMAP_URLS=["/sitemap.xml", f"/{SECRET}/sitemap.xml"])
        served = _served(client)
        assert SECRET not in served and served.endswith("/sitemap.xml\n")

    def test_render(self, hide):
        assert SECRET not in _publish(BODY).render()

    def test_render_body_is_the_stored_body(self, hide):
        assert HIDDEN_LINE in _publish(BODY).render_body()


# --- admin --------------------------------------------------------------------------------------


@pytest.fixture
def admin_client(client, django_user_model):
    user = django_user_model.objects.create_superuser("admin", "admin@example.com", "pw")
    client.force_login(user)
    return client


class TestAdmin:
    def test_add_form_starts_without_hidden_lines(self, hide, admin_client):
        _publish(BODY)
        response = admin_client.get("/admin/seo_suite/robotstxt/add/")
        assert response.status_code == 200
        assert response.context["adminform"].form.initial["content"] == KEPT

    def test_change_view_says_the_lines_are_not_served(self, hide, admin_client):
        version = _publish(BODY)
        response = admin_client.get(f"/admin/seo_suite/robotstxt/{version.pk}/change/")
        assert response.status_code == 200
        texts = [str(message) for message in response.context["messages"]]
        assert any("left out when robots.txt is served" in text for text in texts)
        assert not any(SECRET in text for text in texts)

    def test_change_view_without_hidden_lines(self, hide, admin_client):
        version = _publish(KEPT)
        response = admin_client.get(f"/admin/seo_suite/robotstxt/{version.pk}/change/")
        assert not any("hidden sitemap" in str(message) for message in response.context["messages"])


# --- checks ---------------------------------------------------------------------------------------


def _ids(messages):
    return [message.id for message in messages]


class TestW037:
    def test_registered(self):
        assert check_hidden_sitemap_lines in ALL_CHECKS and check_robots_public_index in ALL_CHECKS

    def test_live_version(self, hide):
        _publish(BODY, site_id=3)
        messages = check_hidden_sitemap_lines(databases=["default"])
        assert _ids(messages) == ["seo_suite.W037"]
        assert "site 3" in messages[0].msg and SECRET not in messages[0].msg + messages[0].hint

    def test_database_read_only_when_asked(self, hide, django_assert_num_queries):
        _publish(BODY)
        with django_assert_num_queries(0):
            assert check_hidden_sitemap_lines() == []

    def test_fallback(self, settings):
        _conf(settings, {"secret_path": SECRET}, ROBOTS_TXT_FALLBACK=BODY)
        assert _ids(check_hidden_sitemap_lines()) == ["seo_suite.W037"]

    def test_history_is_not_reported(self, hide):
        RobotsTxt.objects.create(content=BODY)  # never active
        assert check_hidden_sitemap_lines(databases=["default"]) == []

    def test_without_hidden_sitemaps(self, settings):
        _conf(settings)
        _publish(BODY)
        assert check_hidden_sitemap_lines(databases=["default"]) == []

    def test_missing_table_is_skipped(self, hide, monkeypatch):
        from django.db import DatabaseError

        def missing(*args, **kwargs):
            raise DatabaseError("no such table")

        monkeypatch.setattr(RobotsTxt.objects, "using", missing)
        assert check_hidden_sitemap_lines(databases=["default"]) == []


class TestW038:
    @pytest.fixture
    def no_public_index(self, settings):
        _conf(settings, {"secret_path": SECRET, "public_index": False}, ROBOTS_SITEMAP_URLS=[])

    @pytest.mark.parametrize("url", ["/sitemap.xml", "https://example.com/sitemap.xml"])
    def test_robots_sitemap_urls(self, settings, url):
        _conf(settings, {"secret_path": SECRET, "public_index": False}, ROBOTS_SITEMAP_URLS=[url])
        assert _ids(check_robots_public_index()) == ["seo_suite.W038"]

    def test_live_version(self, no_public_index):
        _publish("User-agent: *\nsitemap:https://example.com/sitemap.xml # index\n")
        assert _ids(check_robots_public_index(databases=["default"])) == ["seo_suite.W038"]
        assert check_robots_public_index() == []

    @pytest.mark.parametrize(
        "line",
        [
            "Sitemap: https://example.com/sitemap.xml",
            "\ufeff\u00a0sitemaps:https://example.com/sitemap.xml",
            "\v\fSITE-MAP https://example.com/sitemap.xml # the index",
            "Sitemap : /sitemap.xml",
        ],
    )
    def test_lenient_key_matching(self, no_public_index, line):
        _publish(f"User-agent: *\n{line}\n")
        assert _ids(check_robots_public_index(databases=["default"])) == ["seo_suite.W038"]

    def test_fallback(self, settings):
        _conf(
            settings,
            {"secret_path": SECRET, "public_index": False},
            ROBOTS_TXT_FALLBACK="User-agent: *\nSitemap: https://example.com/sitemap.xml\n",
        )
        assert _ids(check_robots_public_index()) == ["seo_suite.W038"]

    def test_other_sitemaps_are_fine(self, settings):
        _conf(
            settings,
            {"secret_path": SECRET, "public_index": False},
            ROBOTS_SITEMAP_URLS=["/sitemap-events.xml", "https://example.com/news/sitemap.xml"],
        )
        assert check_robots_public_index() == []

    def test_public_index_on(self, settings):
        _conf(settings, {"secret_path": SECRET}, ROBOTS_SITEMAP_URLS=["/sitemap.xml"])
        assert check_robots_public_index() == []

    def test_without_hidden_sitemaps(self, settings):
        _conf(settings, ROBOTS_SITEMAP_URLS=["/sitemap.xml"])
        assert check_robots_public_index() == []

    def test_index_mounted_elsewhere(self, settings, monkeypatch):
        """The project's own /sitemap.xml is not the package's index: only the reversed path counts."""
        import django.urls

        monkeypatch.setattr(django.urls, "reverse", lambda name, *a, **kw: "/maps/index.xml")
        _conf(settings, {"secret_path": SECRET, "public_index": False}, ROBOTS_SITEMAP_URLS=["/sitemap.xml"])
        assert check_robots_public_index() == []
        settings.SEO_SUITE = {**settings.SEO_SUITE, "ROBOTS_SITEMAP_URLS": ["/maps/index.xml"]}
        assert _ids(check_robots_public_index()) == ["seo_suite.W038"]

    def test_index_not_in_the_urlconf_falls_back_to_sitemap_xml(self, settings, monkeypatch):
        import django.urls

        def no_match(*args, **kwargs):
            raise django.urls.NoReverseMatch("not mounted")

        monkeypatch.setattr(django.urls, "reverse", no_match)
        _conf(settings, {"secret_path": SECRET, "public_index": False}, ROBOTS_SITEMAP_URLS=["/sitemap.xml"])
        assert _ids(check_robots_public_index()) == ["seo_suite.W038"]


def test_w037_survives_a_failing_line_check(hide, monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr(hidden, "hidden_sitemap_lines", boom)
    with caplog.at_level(logging.ERROR, logger="seo_suite"):
        assert check_hidden_sitemap_lines() == []
    assert "W037" in caplog.text


def test_config_is_read_from_settings(hide):
    assert hidden_sitemaps().prefix == SECRET
