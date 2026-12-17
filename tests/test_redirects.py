"""Redirect manager (seo_suite.contrib.redirects): model, lookup, middleware, validation, admin, checks."""

import logging
from unittest import mock

import pytest
from django.apps import apps as _apps
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models.query import QuerySet
from django.http import HttpResponseNotFound
from django.test import Client, override_settings

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

from seo_suite.contrib.redirects import RedirectMatch, hits, lookup, match, middleware, normalise  # noqa: E402
from seo_suite.contrib.redirects.models import Redirect  # noqa: E402
from seo_suite.contrib.redirects.regex import MAX_REGEX_PATH  # noqa: E402
from seo_suite.contrib.redirects.validation import MAX_HOPS, validate_rule  # noqa: E402

pytestmark = pytest.mark.django_db

MIDDLEWARE = "seo_suite.contrib.redirects.middleware.RedirectMiddleware"
CACHE_ON = {"CACHE_TTL": 60}
REGEX_ON = {"REDIRECTS_REGEX": True}
HITS_ON = {"REDIRECTS_TRACK_HITS": True}


@pytest.fixture(autouse=True)
def _fresh_state():
    lookup.reset_regex_memo()
    hits.reset()
    lookup._last_logged.clear()
    middleware._next_error_log = 0.0
    yield
    lookup.reset_regex_memo()
    hits.reset()


def rule(source, target="/new/", **kwargs):
    return Redirect.objects.create(source=source, target=target, **kwargs)


def seo_suite(**extra):
    """``override_settings(SEO_SUITE=...)`` keeping the test settings' defaults."""
    from django.conf import settings

    return override_settings(SEO_SUITE={**settings.SEO_SUITE, **extra})


def prime_site_cache(client):
    # django.contrib.sites caches the current site after its first query.
    from django.test import RequestFactory

    from seo_suite.sites import get_current_site_id

    get_current_site_id(RequestFactory().get("/"))


# --- model ----------------------------------------------------------------------


class TestModel:
    def test_save_normalises_and_sets_keys(self):
        r = rule("old-page/", language="EN_us", site_id=3)
        r.refresh_from_db()
        assert r.source == "/old-page"
        assert r.language == "en-us"
        assert r.site_scope == 3
        assert len(r.match_key) == 64
        assert r.target_key == normalise.target_key("/new/")

    def test_all_sites_scope_is_zero(self):
        assert rule("/a").site_scope == 0

    def test_duplicate_all_sites_rule_refused_by_the_database(self):
        rule("/dup")
        with pytest.raises(IntegrityError), transaction.atomic():
            rule("/dup/", target="/other/")

    def test_duplicate_site_rule_refused_by_the_database(self):
        rule("/dup", site_id=2)
        with pytest.raises(IntegrityError), transaction.atomic():
            rule("/dup", target="/other/", site_id=2)

    def test_same_source_other_scope_allowed(self):
        rule("/same")
        rule("/same", site_id=2)
        rule("/same", language="en")
        assert Redirect.objects.count() == 3

    def test_scope_out_of_step_refused_by_the_database(self):
        r = rule("/a")
        with pytest.raises(IntegrityError), transaction.atomic():
            Redirect.objects.filter(pk=r.pk).update(site_id=5, site_scope=0)

    def test_all_sites_row_with_a_site_scope_refused(self):
        # (NULL, 5): the check must be FALSE, not UNKNOWN, for a NULL site_id
        r = rule("/a")
        with pytest.raises(IntegrityError), transaction.atomic():
            Redirect.objects.filter(pk=r.pk).update(site_scope=5)

    def test_update_of_site_id_keeps_the_scope(self):
        r = rule("/a")
        Redirect.objects.filter(pk=r.pk).update(site_id=5)
        r.refresh_from_db()
        assert (r.site_id, r.site_scope) == (5, 5)
        Redirect.objects.filter(pk=r.pk).update(site_id=None)
        r.refresh_from_db()
        assert (r.site_id, r.site_scope) == (None, 0)

    def test_update_of_key_columns_refused(self):
        rule("/a")
        with pytest.raises(ValueError, match="source"):
            Redirect.objects.update(source="/b")

    def test_bulk_create_computes_keys(self):
        Redirect.objects.bulk_create([Redirect(source="/bulk/", target="/n/", site_id=2, language="EN")])
        r = Redirect.objects.get()
        assert (r.source, r.language, r.site_scope) == ("/bulk", "en", 2)
        assert match("/bulk", 2, "en").rule_id == r.pk

    def test_unknown_status_refused_by_the_database(self):
        r = rule("/a")
        with pytest.raises(IntegrityError), transaction.atomic():
            Redirect.objects.filter(pk=r.pk).update(status=200)

    def test_update_fields_keeps_derived_columns_in_step(self):
        r = rule("/a")
        r.site_id = 4
        r.save(update_fields=["site_id"])
        r.refresh_from_db()
        assert r.site_scope == 4

    def test_str(self):
        assert str(rule("/a", target="/b")) == "/a → /b"
        assert str(rule("/g", target="", status=410)) == "/g → 410"


# --- lookup ---------------------------------------------------------------------


class TestMatch:
    def test_exact_match(self):
        r = rule("/old", target="/new/", status=301)
        found = match("/old/", None)
        assert found == RedirectMatch(
            rule_id=r.pk, status=301, target="/new/", keep_query=True, is_internal=True, match_type="exact"
        )

    def test_trailing_slash_and_encoding_equivalence(self):
        rule("/caf%C3%A9/menu/")
        assert match("/café/menu", None) is not None
        assert match("/café//menu/", None) is not None

    def test_request_path_is_not_decoded_twice(self):
        # path_info is already decoded: a literal "%2F" in it is not a slash
        rule("/a/b")
        assert match("/a/b", None) is not None
        assert match("/a%2Fb", None) is None
        rule("/x%252Fy")
        assert match("/x%2Fy", None) is not None

    def test_case_sensitive(self):
        rule("/About")
        assert match("/about", None) is None

    def test_no_rule(self):
        assert match("/missing", None) is None

    def test_disabled_rule_ignored(self):
        rule("/off", enabled=False)
        assert match("/off", None) is None

    def test_path_with_query_is_no_match(self):
        assert match("/a?b", None) is None

    def test_too_long_path_is_no_match(self):
        assert match("/" + "a" * 2001, None) is None

    def test_site_specific_beats_all_sites(self):
        rule("/p", target="/all/")
        rule("/p", target="/five/", site_id=5)
        assert match("/p", 5).target == "/five/"
        assert match("/p", 9).target == "/all/"
        assert match("/p", None).target == "/all/"

    def test_site_rule_not_used_for_other_sites(self):
        rule("/p", site_id=5)
        assert match("/p", 6) is None
        assert match("/p", None) is None

    def test_language_specific_beats_all_languages(self):
        rule("/p", target="/all/")
        rule("/p", target="/en/", language="en")
        assert match("/p", None, "en").target == "/en/"
        assert match("/p", None, "ru").target == "/all/"
        assert match("/p", None).target == "/all/"

    def test_site_outweighs_language(self):
        rule("/p", target="/lang/", language="en")
        rule("/p", target="/site/", site_id=2)
        assert match("/p", 2, "en").target == "/site/"

    def test_language_compared_normalised(self):
        rule("/p", language="pt-br")
        assert match("/p", None, "pt_BR") is not None

    def test_odd_site_id_treated_as_none(self):
        rule("/p")
        assert match("/p", "not-a-number") is not None

    def test_one_query_without_cache(self, django_assert_num_queries):
        rule("/p")
        with django_assert_num_queries(1):
            assert match("/p", 1, "en") is not None
        with django_assert_num_queries(1):
            assert match("/nothing", 1, "en") is None

    def test_no_query_with_cache(self, django_assert_num_queries):
        rule("/p")
        with seo_suite(**CACHE_ON):
            match("/p", None)
            match("/nothing", None)
            with django_assert_num_queries(0):
                assert match("/p", None) is not None
            # a path without a rule is not cached (every visitor path would take an entry)
            with django_assert_num_queries(1):
                assert match("/nothing", None) is None

    def test_cache_expires_when_a_rule_changes(self, django_capture_on_commit_callbacks):
        with seo_suite(**CACHE_ON):
            assert match("/p", None) is None
            with django_capture_on_commit_callbacks(execute=True):
                rule("/p")
            assert match("/p", None) is not None
            with django_capture_on_commit_callbacks(execute=True):
                Redirect.objects.get(source="/p").delete()
            assert match("/p", None) is None

    def test_hash_collision_cannot_match_another_path(self):
        r = rule("/real")
        Redirect.objects.filter(pk=r.pk).update(match_key=normalise.match_key("exact", "", "/other"))
        assert match("/other", None) is None

    def test_pure_no_writes(self, django_assert_num_queries):
        rule("/p")
        with seo_suite(**HITS_ON), django_assert_num_queries(1):
            match("/p", None)
        assert Redirect.objects.get().hits == 0


class TestRegex:
    def test_ignored_when_setting_off(self):
        rule(r"/old/(\d+)", target=r"/new/\1", match_type="regex")
        assert match("/old/12", None) is None

    def test_match_and_expand(self):
        rule(r"/old/(\d+)", target=r"/new/\1/", match_type="regex")
        with seo_suite(**REGEX_ON):
            found = match("/old/12/", None)
        assert found.target == "/new/12/"
        assert found.match_type == "regex"
        assert found.is_internal

    def test_exact_rules_win(self):
        rule(r"/old/(.*)", target="/regex/", match_type="regex")
        rule("/old/x", target="/exact/")
        with seo_suite(**REGEX_ON):
            assert match("/old/x", None).target == "/exact/"
            assert match("/old/y", None).target == "/regex/"

    def test_specific_regex_first_then_id_order(self):
        rule(r"/a/(.*)", target="/first/", match_type="regex")
        rule(r"/a/b(.*)", target="/second/", match_type="regex")
        rule(r"/a/(.*)", target="/site/", match_type="regex", site_id=3)
        with seo_suite(**REGEX_ON):
            assert match("/a/bc", None).target == "/first/"
            assert match("/a/bc", 3).target == "/site/"

    def test_open_redirect_case_returns_404(self, rf):
        # The case from the design: /(.*) -> /\1 on the path //evil.example.
        from seo_suite.contrib.redirects.middleware import RedirectMiddleware

        rule(r"/(.*)", target=r"/\1", match_type="regex")
        request = rf.get("/")
        request.path_info = request.path = "//evil.example"
        middleware = RedirectMiddleware(lambda req: HttpResponseNotFound())
        with seo_suite(**REGEX_ON):
            response = middleware(request)
        assert response.status_code == 404

    def test_expansion_to_the_same_path_is_no_match(self):
        rule(r"/(.*)", target=r"/\1/", match_type="regex")
        with seo_suite(**REGEX_ON):
            assert match("/page", None) is None

    def test_group_with_leading_slash_cannot_make_a_host(self, caplog):
        rule(r"/x(.*)", target=r"/\1", match_type="regex")
        with seo_suite(**REGEX_ON), caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert match("/x/evil.example", None) is None
        assert "unsafe target" in caplog.text

    def test_open_redirect_through_http_returns_404(self, client):
        rule(r"/x(.*)", target=r"/\1", match_type="regex")
        with seo_suite(**REGEX_ON):
            assert client.get("/x/evil.example").status_code == 404

    def test_gone_without_target(self):
        rule(r"/gone/.*", target="", status=410, match_type="regex")
        with seo_suite(**REGEX_ON):
            assert match("/gone/x", None).status == 410

    def test_memo_queries(self, django_assert_num_queries):
        rule(r"/r/(.*)", target=r"/n/\1", match_type="regex")
        with seo_suite(**REGEX_ON):
            with django_assert_num_queries(2):  # exact lookup + loading the regex rules
                match("/r/a", None)
            with django_assert_num_queries(1):  # exact lookup only: the memo holds the regex rules
                match("/r/b", None)

    def test_memo_reloads_after_30_seconds(self, django_assert_num_queries):
        rule(r"/r/(.*)", target=r"/n/\1", match_type="regex")
        with seo_suite(**REGEX_ON):
            match("/r/a", None)
            later = lookup.time.monotonic() + lookup.REGEX_MEMO_SECONDS + 1
            with mock.patch.object(lookup.time, "monotonic", return_value=later), django_assert_num_queries(2):
                match("/r/b", None)

    def test_memo_reloads_when_the_generation_changes(self, django_capture_on_commit_callbacks):
        with seo_suite(**REGEX_ON):
            assert match("/r/a", None) is None
            with django_capture_on_commit_callbacks(execute=True):
                rule(r"/r/(.*)", target=r"/n/\1", match_type="regex")
            assert match("/r/a", None).target == "/n/a"

    def test_no_query_with_cache(self, django_assert_num_queries):
        rule(r"/r/(.*)", target=r"/n/\1", match_type="regex")
        with seo_suite(**REGEX_ON, **CACHE_ON):
            match("/r/a", None)
            lookup.reset_regex_memo()  # another process: the rules come from the cache
            with django_assert_num_queries(1):  # only the exact lookup, which found nothing
                assert match("/r/a", None).target == "/n/a"

    def test_long_paths_never_tested(self):
        rule(r"/(.*)", target="/n/", match_type="regex")
        with seo_suite(**REGEX_ON):
            assert match("/" + "a" * (MAX_REGEX_PATH - 1), None) is not None
            assert match("/" + "a" * MAX_REGEX_PATH, None) is None
            assert match("/" + "a" * 2000, None) is None

    @pytest.mark.parametrize(
        ("pattern", "path"),
        [
            (r"/blog/([^/]+)\.html", "/blog/" + "-" * 505),
            (r"/a/([^/]*)/(.*)", "/a/" + "x" * 505),
            (r"/(?:[a-z]+-)?(\d+)", "/" + "a-" * 255),
            (r"/shop/(.*)", "/shop/" + "z" * 505),
        ],
    )
    def test_allowed_pattern_on_long_path_is_fast(self, pattern, path):
        import time

        rule(pattern, target="/n/", match_type="regex")
        with seo_suite(**REGEX_ON):
            match("/warm", None)
            started = time.perf_counter()
            match(path + "!", None)
            assert time.perf_counter() - started < 0.05

    def test_dot_segments_in_expansion_refused(self):
        rule(r"/r/(.*)", target=r"/n/\1", match_type="regex")
        with seo_suite(**REGEX_ON):
            assert match("/r/../../admin", None) is None
            assert match("/r/a.b/c", None).target == "/n/a.b/c"

    def test_unsafe_target_is_logged_once(self, caplog):
        # saved without validation (the admin refuses "/\1"): "(.*)" captures the leading "/"
        rule(r"(.*)", target=r"/\1", match_type="regex")
        with seo_suite(**REGEX_ON), caplog.at_level(logging.WARNING, logger="seo_suite"):
            for n in range(5):
                assert match(f"/evil{n}.example/x", None) is None
        assert caplog.text.count("unsafe target") == 1
        assert "evil" not in caplog.text


# --- middleware -----------------------------------------------------------------


class TestMiddleware:
    @pytest.mark.parametrize("status", [301, 302, 307, 308])
    def test_redirect_statuses(self, client, status):
        rule("/old", target="/new/", status=status)
        response = client.get("/old/")
        assert response.status_code == status
        assert response["Location"] == "/new/"

    def test_gone(self, client):
        rule("/gone", target="", status=410)
        assert client.get("/gone").status_code == 410

    def test_unavailable_for_legal_reasons(self, client):
        rule("/legal", target="", status=451)
        assert client.get("/legal").status_code == 451

    def test_external_target(self, client):
        rule("/ext", target="https://example.com/landing")
        assert client.get("/ext")["Location"] == "https://example.com/landing"

    def test_keep_query(self, client):
        rule("/q", target="/new/?ref=1#top")
        assert client.get("/q", {"utm_source": "x"})["Location"] == "/new/?ref=1&utm_source=x#top"

    def test_drop_query(self, client):
        rule("/q", target="/new/", keep_query=False)
        assert client.get("/q", {"utm_source": "x"})["Location"] == "/new/"

    def test_live_page_never_overridden(self, client):
        rule("/en/about", target="/elsewhere/")
        assert client.get("/en/about/").status_code == 200

    def test_script_prefix(self, client):
        # A sub-path deployment: the WSGI handler sets the prefix from SCRIPT_NAME.
        from django.urls import clear_script_prefix, set_script_prefix

        rule("/old", target="/new/")
        rule("/ext", target="https://example.com/x")
        set_script_prefix("/app/")
        try:
            assert client.get("/old")["Location"] == "/app/new/"
            assert client.get("/ext")["Location"] == "https://example.com/x"
        finally:
            clear_script_prefix()

    def test_post_is_redirected_too(self, client):
        rule("/form", target="/new/", status=308)
        assert client.post("/form").status_code == 308

    def test_disallowed_redirect_falls_back_to_404(self, client, caplog):
        r = rule("/old")
        Redirect.objects.filter(pk=r.pk).update(target="mailto:x@example.com")
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert client.get("/old").status_code == 404

    def test_database_error_keeps_the_404(self, client, caplog):
        with mock.patch.object(lookup, "query_exact_rule", side_effect=DatabaseError("down")):
            with caplog.at_level(logging.ERROR, logger="seo_suite"):
                assert client.get("/old").status_code == 404
        assert "redirect lookup failed" in caplog.text

    def test_site_of_the_request(self, client):
        rule("/p", target="/one/", site_id=1)
        rule("/p", target="/all/")
        with seo_suite(SITE_ID_RESOLVER="tests.test_redirects.site_two"):
            assert client.get("/p")["Location"] == "/all/"
        expected = "/one/" if _apps.is_installed("django.contrib.sites") else "/all/"
        assert client.get("/p")["Location"] == expected

    def test_language_of_the_request(self, client):
        rule("/p", target="/ru/", language="ru")
        rule("/p", target="/all/")
        assert client.get("/p")["Location"] == "/all/"
        with override_settings(LANGUAGE_CODE="ru"):
            assert client.get("/p")["Location"] == "/ru/"


def site_two(request):
    return 2


class TestRequestCost:
    """Queries the feature adds to a 200 and to a 404, with the middleware on and off."""

    def test_200_costs_nothing(self, client, django_assert_num_queries):
        rule("/x")
        prime_site_cache(client)
        with django_assert_num_queries(0):
            assert client.get("/en/about/").status_code == 200

    def test_200_without_the_feature(self, client, django_assert_num_queries):
        prime_site_cache(client)
        with override_settings(MIDDLEWARE=[m for m in _middleware() if m != MIDDLEWARE]):
            client = Client()  # a client keeps the middleware chain it loaded first
            with django_assert_num_queries(0):
                assert client.get("/en/about/").status_code == 200

    def test_404_without_the_feature(self, client, django_assert_num_queries):
        rule("/old")
        prime_site_cache(client)
        with override_settings(MIDDLEWARE=[m for m in _middleware() if m != MIDDLEWARE]):
            client = Client()  # a client keeps the middleware chain it loaded first
            with django_assert_num_queries(0):
                assert client.get("/old").status_code == 404

    def test_404_no_rule(self, client, django_assert_num_queries):
        prime_site_cache(client)
        with django_assert_num_queries(1):
            assert client.get("/missing").status_code == 404

    def test_404_matched(self, client, django_assert_num_queries):
        rule("/old")
        prime_site_cache(client)
        with django_assert_num_queries(1):
            assert client.get("/old").status_code == 301

    def test_404_matched_with_cache(self, client, django_assert_num_queries):
        rule("/old")
        prime_site_cache(client)
        with seo_suite(**CACHE_ON):
            client.get("/old")
            with django_assert_num_queries(0):
                assert client.get("/old").status_code == 301

    def test_404_regex_on(self, client, django_assert_num_queries):
        rule(r"/r/(.*)", target=r"/n/\1", match_type="regex")
        prime_site_cache(client)
        with seo_suite(**REGEX_ON):
            with django_assert_num_queries(2):
                assert client.get("/r/a").status_code == 301
            with django_assert_num_queries(1):
                assert client.get("/missing").status_code == 404

    def test_hit_counting_adds_one_write_per_minute(self, client, django_assert_num_queries):
        rule("/old")
        prime_site_cache(client)
        with seo_suite(**HITS_ON):
            with django_assert_num_queries(2):  # lookup + the hit write
                client.get("/old")
            with django_assert_num_queries(1):  # buffered
                client.get("/old")


def _middleware():
    from django.conf import settings

    return list(settings.MIDDLEWARE)


def _others():
    return [m for m in _middleware() if m != MIDDLEWARE]


class TestMiddlewareOrder:
    """Placed first, the middleware sees the final status: Django's own 404 fixes win."""

    def test_append_slash_wins(self, client):
        rule("/en/about", target="/elsewhere/")
        stack = [MIDDLEWARE, "django.middleware.common.CommonMiddleware", *_others()]
        with override_settings(MIDDLEWARE=stack, APPEND_SLASH=True):
            response = client.get("/en/about")
        assert response.status_code == 301
        assert response["Location"] == "/en/about/"

    def test_locale_redirect_wins(self, client):
        rule("/about", target="/elsewhere/")
        stack = [MIDDLEWARE, *_others(), "django.middleware.locale.LocaleMiddleware"]
        with override_settings(MIDDLEWARE=stack):
            response = client.get("/about/")
        assert response.status_code == 302
        assert response["Location"] == "/en/about/"

    def test_rule_applies_when_django_has_no_fix(self, client):
        rule("/gone-for-good", target="/new/")
        stack = [
            MIDDLEWARE,
            "django.middleware.common.CommonMiddleware",
            *_others(),
            "django.middleware.locale.LocaleMiddleware",
        ]
        with override_settings(MIDDLEWARE=stack, APPEND_SLASH=True):
            assert client.get("/gone-for-good/")["Location"] == "/new/"


# --- hit counts -----------------------------------------------------------------


class TestHits:
    def test_off_by_default(self, client):
        rule("/old")
        client.get("/old")
        assert Redirect.objects.get().hits == 0

    def test_first_hit_written_then_buffered(self, client):
        rule("/old")
        with seo_suite(**HITS_ON):
            client.get("/old")
            client.get("/old")
            client.get("/old")
        r = Redirect.objects.get()
        assert r.hits == 1
        assert r.last_hit_at is not None
        assert hits._pending[r.pk] == 2

    def test_buffer_flushed_after_a_minute(self, client):
        r = rule("/old")
        with seo_suite(**HITS_ON):
            client.get("/old")
            client.get("/old")
            later = hits.time.monotonic() + hits.FLUSH_SECONDS + 1
            with mock.patch.object(hits.time, "monotonic", return_value=later):
                client.get("/old")
        r.refresh_from_db()
        assert r.hits == 3

    def test_check_requests_not_counted(self, client):
        rule("/old")
        with seo_suite(**HITS_ON):
            client.get("/old", SEO_SUITE_CHECK="1")
        assert Redirect.objects.get().hits == 0

    def test_write_error_keeps_the_response(self, client, caplog):
        rule("/old")
        failing = mock.patch.object(QuerySet, "update", side_effect=DatabaseError("database is locked"))
        with seo_suite(**HITS_ON), caplog.at_level(logging.ERROR, logger="seo_suite"):
            with failing:
                assert client.get("/old").status_code == 301
            assert "could not write redirect hit counts" in caplog.text
            caplog.clear()
            with failing:
                hits._write(1, 1)
            assert caplog.text == ""  # logged at most once a minute


# --- validation -----------------------------------------------------------------


def build(source="/old", target="/new/", **kwargs):
    return Redirect(source=source, target=target, **kwargs)


class TestValidation:
    def test_valid(self):
        result = validate_rule(build())
        assert result.ok

    @pytest.mark.parametrize("source", ["", "/a?x=1", "/a#b", "/" + "a" * 2000, "/a%0Ab"])
    def test_bad_source(self, source):
        assert "source" in validate_rule(build(source=source)).errors

    @pytest.mark.parametrize(
        "target", ["javascript:alert(1)", "//evil.example", "/\\evil.example", "/a\nb", "new", "ftp://x/"]
    )
    def test_bad_target(self, target):
        assert "target" in validate_rule(build(target=target)).errors

    def test_redirect_needs_target(self):
        assert "target" in validate_rule(build(target="")).errors

    def test_gone_takes_no_target(self):
        assert "target" in validate_rule(build(status=410)).errors
        assert validate_rule(build(status=451, target="")).ok

    def test_bad_language(self):
        assert "language" in validate_rule(build(language="*")).errors
        assert validate_rule(build(language="pt_BR")).ok

    def test_self_redirect(self):
        assert "target" in validate_rule(build(source="/a/", target="/a")).errors

    def test_loop(self):
        rule("/b", target="/c")
        rule("/c", target="/a")
        assert "loop" in " ".join(validate_rule(build(source="/a", target="/b")).errors["target"])

    def test_chain_is_a_warning_with_final_target(self):
        rule("/b", target="/c")
        rule("/c", target="https://example.com/end")
        result = validate_rule(build(source="/a", target="/b"))
        assert result.ok
        assert "https://example.com/end" in result.warnings[0]

    def test_chain_of_ten_hops_refused(self):
        for i in range(MAX_HOPS):
            rule(f"/h{i}", target=f"/h{i + 1}")
        result = validate_rule(build(source="/start", target="/h0"))
        assert "target" in result.errors

    def test_chain_of_nine_hops_accepted(self):
        for i in range(MAX_HOPS - 1):
            rule(f"/h{i}", target=f"/h{i + 1}")
        assert validate_rule(build(source="/start", target="/h0")).ok

    def test_save_costs_bounded_queries(self, django_assert_max_num_queries):
        for i in range(MAX_HOPS - 1):
            rule(f"/h{i}", target=f"/h{i + 1}")
        # duplicate check, one query per hop, and two to list the finer scopes
        with django_assert_max_num_queries(MAX_HOPS + 3):
            validate_rule(build(source="/start", target="/h0"))

    def test_editing_a_rule_ignores_its_old_self(self):
        r = rule("/a", target="/b")
        r.target = "/c"
        assert validate_rule(r).ok

    def test_duplicate(self):
        rule("/a")
        assert "source" in validate_rule(build(source="/a/")).errors
        assert validate_rule(build(source="/a", site_id=3)).ok

    def test_source_matching_a_url_pattern_warns(self):
        result = validate_rule(build(source="/en/about/"))
        assert result.ok
        assert "URL pattern" in result.warnings[0]

    def test_regex(self):
        assert validate_rule(build(source=r"/old/(\d+)", target=r"/new/\1", match_type="regex")).ok
        assert validate_rule(build(source=r"/old/(\d+)", target=r"https://example.com/\1", match_type="regex")).ok
        assert "source" in validate_rule(build(source=r"/(a+)+", match_type="regex")).errors
        assert "target" in validate_rule(build(source=r"/old/(\d+)", target=r"/new/\2", match_type="regex")).errors
        assert "target" in validate_rule(build(source=r"/(.*)", target=r"https://\1/", match_type="regex")).errors

    def test_full_clean_raises(self):
        with pytest.raises(ValidationError) as excinfo:
            build(target="javascript:alert(1)").full_clean()
        assert "target" in excinfo.value.message_dict


# --- admin ----------------------------------------------------------------------


@pytest.fixture
def superuser_client(django_user_model):
    user = django_user_model.objects.create_superuser("admin", "admin@example.com", "pw")
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def editor_client(django_user_model):
    from django.contrib.auth.models import Permission

    user = django_user_model.objects.create_user("editor", "editor@example.com", "pw", is_staff=True)
    for codename in ("view_redirect", "add_redirect", "change_redirect", "delete_redirect"):
        user.user_permissions.add(Permission.objects.get(codename=codename))
    client = Client()
    client.force_login(user)
    return client


ADMIN = "/admin/seo_suite_redirects/redirect/"


def _form(**overrides):
    data = {
        "source": "/old",
        "match_type": "exact",
        "target": "/new/",
        "status": "301",
        "keep_query": "on",
        "enabled": "on",
        "site_id": "",
        "language": "",
        "note": "",
    }
    data.update(overrides)
    return data


class TestAdmin:
    def test_changelist_and_search(self, superuser_client):
        rule("/alpha")
        response = superuser_client.get(ADMIN, {"q": "alph"})
        assert response.status_code == 200
        assert b"/alpha" in response.content

    def test_site_filter(self, superuser_client):
        rule("/one", site_id=1)
        rule("/all")
        response = superuser_client.get(ADMIN, {"site_scope": "1"})
        assert b"/one" in response.content
        assert b"/all" not in response.content

    def test_add_prefilled_from_query(self, superuser_client):
        response = superuser_client.get(ADMIN + "add/", {"source": "/from-404-log"})
        assert b'value="/from-404-log"' in response.content

    def test_add_validates(self, superuser_client):
        response = superuser_client.post(ADMIN + "add/", _form(target="javascript:alert(1)"))
        assert response.status_code == 200
        assert not Redirect.objects.exists()

    def test_add_with_chain_warning(self, superuser_client):
        rule("/b", target="/c")
        response = superuser_client.post(ADMIN + "add/", _form(source="/a", target="/b"), follow=True)
        assert Redirect.objects.filter(source="/a").exists()
        assert "redirected again" in response.content.decode()

    def test_editor_cannot_add_regex(self, editor_client):
        response = editor_client.post(ADMIN + "add/", _form(source=r"/old/(.*)", match_type="regex"))
        assert response.status_code == 200
        assert not Redirect.objects.exists()

    def test_editor_cannot_change_or_delete_regex(self, editor_client):
        r = rule(r"/old/(.*)", match_type="regex")
        assert editor_client.post(f"{ADMIN}{r.pk}/change/", _form(source="/x")).status_code in (200, 403)
        r.refresh_from_db()
        assert r.source == r"/old/(.*)"
        assert editor_client.post(f"{ADMIN}{r.pk}/delete/", {"post": "yes"}).status_code == 403

    def test_editor_cannot_turn_exact_into_regex(self, editor_client):
        r = rule("/old")
        response = editor_client.post(f"{ADMIN}{r.pk}/change/", _form(source=r"/old/(.*)", match_type="regex"))
        assert response.status_code == 200  # form error
        r.refresh_from_db()
        assert r.match_type == "exact"

    def test_editor_cannot_save_as_new_regex(self, editor_client):
        r = rule("/old")
        editor_client.post(
            f"{ADMIN}{r.pk}/change/", {**_form(source=r"/o/(.*)", match_type="regex"), "_saveasnew": "1"}
        )
        assert not Redirect.objects.filter(match_type="regex").exists()

    def test_editor_bulk_delete_with_regex_refused(self, editor_client):
        exact = rule("/a")
        regex = rule(r"/r/(.*)", match_type="regex")
        response = editor_client.post(
            ADMIN, {"action": "delete_selected", "_selected_action": [exact.pk, regex.pk], "post": "yes"}
        )
        assert response.status_code == 403
        assert Redirect.objects.filter(pk=regex.pk).exists()

    def test_superuser_can_add_regex(self, superuser_client):
        superuser_client.post(ADMIN + "add/", _form(source=r"/old/(.*)", target=r"/new/\1", match_type="regex"))
        assert Redirect.objects.filter(match_type="regex").exists()

    def test_disable_action_skips_regex_for_editor(self, editor_client):
        exact = rule("/a")
        regex = rule(r"/r/(.*)", match_type="regex")
        editor_client.post(ADMIN, {"action": "disable_rules", "_selected_action": [exact.pk, regex.pk]})
        exact.refresh_from_db()
        regex.refresh_from_db()
        assert not exact.enabled
        assert regex.enabled

    def test_enable_action(self, superuser_client):
        r = rule("/a", enabled=False)
        superuser_client.post(ADMIN, {"action": "enable_rules", "_selected_action": [r.pk]})
        r.refresh_from_db()
        assert r.enabled

    def test_flatten_action(self, superuser_client):
        a = rule("/a", target="/b")
        rule("/b", target="/c")
        superuser_client.post(ADMIN, {"action": "flatten_chains", "_selected_action": [a.pk]})
        a.refresh_from_db()
        assert a.target == "/c"

    def test_grouped_with_the_suite(self, superuser_client):
        response = superuser_client.get("/admin/")
        assert response.status_code == 200
        groups = [app["app_label"] for app in response.context["app_list"]]
        assert "seo_suite_redirects" not in groups or groups.count("seo_suite_redirects") == 1


# --- system checks --------------------------------------------------------------


class TestChecks:
    def _ids(self, messages):
        return [m.id for m in messages]

    def test_test_settings_are_clean(self):
        from django.core import checks

        assert checks.run_checks(tags=["seo_suite"], databases=["default"]) == []

    def test_middleware_missing(self):
        from seo_suite.contrib.redirects.checks import check_middleware

        with override_settings(MIDDLEWARE=[]):
            assert self._ids(check_middleware()) == ["seo_suite.W020"]

    def test_middleware_below_common_or_locale(self):
        from seo_suite.contrib.redirects.checks import check_middleware

        for other in ("django.middleware.common.CommonMiddleware", "django.middleware.locale.LocaleMiddleware"):
            with override_settings(MIDDLEWARE=[other, MIDDLEWARE]):
                assert self._ids(check_middleware()) == ["seo_suite.W021"]
            with override_settings(MIDDLEWARE=[MIDDLEWARE, other]):
                assert check_middleware() == []

    def test_boolean_settings(self):
        from seo_suite.contrib.redirects.checks import check_boolean_settings

        with seo_suite(REDIRECTS_REGEX="False", REDIRECTS_TRACK_HITS=1):
            assert self._ids(check_boolean_settings()) == ["seo_suite.E020", "seo_suite.E020"]

    def test_regex_rows_while_off(self):
        from seo_suite.contrib.redirects.checks import check_regex_rows

        rule(r"/r/(.*)", match_type="regex")
        assert check_regex_rows() == []  # not a database check run
        assert self._ids(check_regex_rows(databases=["default"])) == ["seo_suite.W022"]
        with seo_suite(**REGEX_ON):
            assert check_regex_rows(databases=["default"]) == []

    def test_regex_rows_without_table(self):
        from seo_suite.contrib.redirects.checks import check_regex_rows

        with mock.patch.object(Redirect.objects, "filter", side_effect=DatabaseError("no table")):
            assert check_regex_rows(databases=["default"]) == []

    def test_keys_known(self):
        from seo_suite.conf import DEFAULTS

        assert DEFAULTS["REDIRECTS_REGEX"] is False
        assert DEFAULTS["REDIRECTS_TRACK_HITS"] is False


class TestReviewFixes:
    def test_length_checked_after_encoding(self):
        r = Redirect(source="/" + "é" * 400, target="/n/")
        with pytest.raises(ValidationError) as exc:
            r.full_clean()
        assert "source" in exc.value.message_dict

    def test_language_longer_than_the_column(self):
        r = Redirect(source="/a", target="/n/", language="en-abcdefgh")
        with pytest.raises(ValidationError) as exc:
            r.full_clean()
        assert "language" in exc.value.message_dict

    def test_base_language_rule_answers_regional_requests(self):
        r = rule("/p", target="/en/", language="en")
        rule("/p", target="/all/")
        assert match("/p", None, "en-us").rule_id == r.pk
        assert match("/p", None, "en_GB").rule_id == r.pk
        assert match("/p", None, "de").target == "/all/"

    def test_exact_language_beats_base_language(self):
        rule("/p", target="/en/", language="en")
        exact = rule("/p", target="/en-us/", language="en-us")
        assert match("/p", None, "en-us").rule_id == exact.pk

    def test_site_outweighs_language(self):
        site = rule("/p", target="/site/", site_id=1)
        rule("/p", target="/lang/", language="en-us")
        assert match("/p", 1, "en-us").rule_id == site.pk

    def test_redirect_keeps_vary_and_varies_on_language(self, client, settings):
        rule("/old", target="/new/")
        settings.USE_I18N = True
        response = Client().get("/old")
        assert response.status_code == 301
        vary = response.headers.get("Vary", "")
        assert "Accept-Language" in vary
        assert "Cookie" in vary

    def test_lookup_survives_a_failing_cache(self, django_assert_num_queries):
        rule("/p")
        with seo_suite(**CACHE_ON), mock.patch("seo_suite.cache.backend._cache") as broken:
            broken.return_value.get.side_effect = ConnectionError("down")
            broken.return_value.set.side_effect = ConnectionError("down")
            broken.return_value.add.side_effect = ConnectionError("down")
            with django_assert_num_queries(1):
                assert match("/p", None) is not None

    def test_failure_logs_are_throttled(self, client, caplog):
        with mock.patch.object(lookup, "query_exact_rule", side_effect=DatabaseError("down")):
            with caplog.at_level(logging.ERROR, logger="seo_suite"):
                for _ in range(5):
                    assert client.get("/old").status_code == 404
        assert caplog.text.count("redirect lookup failed") == 1

    def test_bulk_changes_invalidates_once(self, django_capture_on_commit_callbacks):
        from seo_suite.contrib.redirects import bulk_changes

        rule("/a")
        rule("/b")
        with django_capture_on_commit_callbacks() as callbacks:
            with bulk_changes():
                Redirect.objects.all().delete()
        assert len(callbacks) == 1


class TestCodeReviewFixes:
    def test_alternations_between_wide_repeats_refused(self):
        from seo_suite.contrib.redirects.regex import pattern_problem

        assert pattern_problem(r"^/[^/]*" + "(?:a|aa|aaa)" * 13 + r"[^/]*c$")
        assert pattern_problem(r"^/[^/]*" + "(?:a|aa)" * 12 + r"[^/]*c$")

    @pytest.mark.parametrize(
        "pattern",
        [
            r"/(?:/[^/]*x[^/]*){20}",  # two repeats in the body: no exemption
            r"/docs(/[a-z0-9-]+)+",  # a segment repeated without bound: write the segments out
            r"/(?:/[^/]+){3}",  # three segments count as three wide repeats
            r"/(?:/[^/]+){2}/(.*)",
            r"/(?:/.+){2}",  # the inner class can match the literal
            r"/(?:[^/]+){5}x",
            r"/(?:[^/]*){20}x",
        ],
    )
    def test_nested_repeats_refused(self, pattern):
        from seo_suite.contrib.redirects.regex import pattern_problem

        assert pattern_problem(pattern)

    def test_fixed_path_segments_allowed(self):
        from seo_suite.contrib.redirects.regex import pattern_problem

        assert pattern_problem(r"/shop(?:/[^/]+){2}") is None
        assert pattern_problem(r"/archive/[0-9]{4}/([0-9]{2})") is None

    def test_stored_refused_regex_is_not_run(self, caplog):
        Redirect.objects.bulk_create([Redirect(source=r"/(?:[^/]*){20}x", target="/n/", match_type="regex")])
        with seo_suite(**REGEX_ON), caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert match("/" + "a" * 100, None) is None
        assert "refused by the pattern check" in caplog.text

    def test_stored_unusable_exact_target_is_not_served(self, client):
        Redirect.objects.bulk_create(
            [Redirect(source="/evil", target="//evil.example/x"), Redirect(source="/empty", target="")]
        )
        assert client.get("/evil").status_code == 404
        assert client.get("/empty").status_code == 404

    def test_bulk_update_keeps_keys(self):
        r = rule("/a", target="/b")
        r.source, r.target, r.site_id = "/c/", "/d", 3
        Redirect.objects.bulk_update([r], ["source", "target", "site_id"])
        r.refresh_from_db()
        assert (r.source, r.site_scope) == ("/c", 3)
        assert r.target_key == normalise.target_key("/d")
        assert match("/c", 3).target == "/d"

    def test_bulk_create_upsert_updates_target_key(self):
        from django.db import connection

        rule("/a", target="/b")
        # MySQL and MariaDB upsert on any unique key and refuse unique_fields
        target = ["match_key", "site_scope"] if connection.features.supports_update_conflicts_with_target else None
        Redirect.objects.bulk_create(
            [Redirect(source="/a", target="/z")],
            update_conflicts=True,
            unique_fields=target,
            update_fields=["target"],
        )
        assert Redirect.objects.get().target_key == normalise.target_key("/z")

    @pytest.mark.parametrize("order", ["site_first", "all_first"])
    def test_loop_through_a_site_rule_refused_in_both_orders(self, order):
        if order == "site_first":
            rule("/b", target="/a", site_id=1)
            new = build(source="/a", target="/b")
        else:
            rule("/a", target="/b")
            new = build(source="/b", target="/a", site_id=1)
        assert "target" in validate_rule(new).errors

    def test_loop_through_a_language_rule_refused(self):
        rule("/b", target="/a", language="en")
        assert "target" in validate_rule(build(source="/a", target="/b")).errors

    def test_shadowed_scope_is_not_a_loop(self):
        rule("/a", target="/elsewhere", site_id=1)  # site 1 never reaches the new rule
        rule("/b", target="/a", site_id=1)
        assert validate_rule(build(source="/a", target="/b")).ok

    def test_non_utf8_source_refused(self):
        assert "source" in validate_rule(build(source="/caf%FF", target="/n/")).errors

    def test_regex_that_cannot_match_warns(self):
        result = validate_rule(build(source=r"/blog/(.*)/$", target=r"/n/\1", match_type="regex"))
        assert result.ok and result.warnings

    def test_enable_action_touches_updated_at(self, superuser_client):
        r = rule("/a", enabled=False)
        before = r.updated_at
        superuser_client.post(ADMIN, {"action": "enable_rules", "_selected_action": [r.pk]})
        r.refresh_from_db()
        assert r.updated_at > before


def test_response_can_opt_out_of_redirects(rf):
    from seo_suite.contrib.redirects.middleware import NO_REDIRECT_ATTRIBUTE, RedirectMiddleware

    rule("/old", target="/new/")
    response = HttpResponseNotFound()
    setattr(response, NO_REDIRECT_ATTRIBUTE, True)
    request = rf.get("/old")
    assert RedirectMiddleware(lambda r: response)(request) is response
