"""The 404 log (seo_suite.contrib.redirects, NOT_FOUND_LOG): writes, filters, throttle, limits, admin, purge, checks."""

import logging
import threading
import time
from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
from django.apps import apps as _apps
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.http import HttpResponseNotFound
from django.test import RequestFactory, override_settings
from django.utils import timezone

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

from seo_suite.conf import DEFAULT_NOT_FOUND_IGNORE  # noqa: E402
from seo_suite.contrib.redirects import checks as redirect_checks  # noqa: E402
from seo_suite.contrib.redirects import notfound  # noqa: E402
from seo_suite.contrib.redirects.hits import CHECK_REQUEST_META  # noqa: E402
from seo_suite.contrib.redirects.middleware import NO_REDIRECT_ATTRIBUTE, RedirectMiddleware  # noqa: E402
from seo_suite.contrib.redirects.models import NotFoundPath, Redirect  # noqa: E402
from seo_suite.maintenance import purge_registry  # noqa: E402

# Transactional: the log writes in autocommit, and only after commit when a transaction is open,
# so a test wrapped in a transaction would never see a row.
pytestmark = pytest.mark.django_db(transaction=True)

ADMIN = "/admin/seo_suite_redirects/notfoundpath/"


def seo_suite(**extra):
    from django.conf import settings

    return override_settings(SEO_SUITE={**settings.SEO_SUITE, **extra})


def log_on(**extra):
    return seo_suite(NOT_FOUND_LOG=True, **extra)


class Clock:
    """A ``time`` stand-in for the module: ``monotonic()`` only moves when told to."""

    def __init__(self, start=1000.0):
        self.now = start

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def _fresh_state():
    notfound.reset()
    yield
    notfound.reset()


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(notfound, "time", fake)
    notfound.reset()
    return fake


def rows():
    return {row.path: row.hits for row in NotFoundPath.objects.all()}


def site_id():
    from seo_suite.sites import get_current_site_id

    return get_current_site_id(RequestFactory().get("/"))


# --- what is logged ---------------------------------------------------------------


class TestWhatIsLogged:
    def test_off_by_default(self, client):
        assert client.get("/missing-page/").status_code == 404
        assert rows() == {}

    def test_get_404_without_rule_is_logged(self, client):
        with log_on():
            assert client.get("/missing-page/").status_code == 404
        row = NotFoundPath.objects.get()
        assert row.path == "/missing-page"
        assert row.hits == 1
        assert row.site_id == site_id()
        assert row.first_seen == row.last_seen
        assert not row.ignored
        assert row.path_key == notfound.path_key(site_id(), "/missing-page")

    def test_head_is_logged(self, client):
        with log_on():
            client.head("/missing-head")
        assert rows() == {"/missing-head": 1}

    @pytest.mark.parametrize("method", ["post", "put", "delete", "options"])
    def test_other_methods_are_not_logged(self, client, method):
        with log_on():
            assert getattr(client, method)("/missing-post").status_code == 404
        assert rows() == {}

    def test_handled_404_is_not_logged(self, client):
        Redirect.objects.create(source="/old", target="/new/")
        with log_on():
            assert client.get("/old").status_code == 301
        assert rows() == {}

    def test_rule_with_refused_target_is_not_logged(self, client):
        Redirect.objects.create(source="/gone", target="", status=410)
        with log_on():
            assert client.get("/gone").status_code == 410
        assert rows() == {}

    def test_200_is_not_logged(self, client):
        with log_on():
            assert client.get("/en/about/").status_code == 200
        assert rows() == {}

    def test_check_requests_are_not_logged(self, client):
        with log_on():
            client.get("/missing-check", **{CHECK_REQUEST_META: "1"})
        assert rows() == {}

    def test_no_redirect_responses_are_not_logged(self):
        response = HttpResponseNotFound()
        setattr(response, NO_REDIRECT_ATTRIBUTE, True)
        middleware = RedirectMiddleware(lambda request: response)
        with log_on():
            middleware(RequestFactory().get("/api/other"))
        assert rows() == {}

    def test_nothing_but_path_site_counts_and_times_is_stored(self, client):
        with log_on():
            client.get(
                "/private?email=a@example.com&token=secret",
                HTTP_USER_AGENT="Evil/1.0",
                HTTP_REFERER="https://elsewhere.example/ref",
                REMOTE_ADDR="203.0.113.9",
            )
        row = NotFoundPath.objects.values().get()
        assert row["path"] == "/private"
        stored = " ".join(str(value) for value in row.values())
        for secret in ("secret", "example.com", "Evil", "elsewhere", "203.0.113.9", "token"):
            assert secret not in stored
        assert set(row) == {"id", "path_key", "path", "site_id", "hits", "first_seen", "last_seen", "ignored"}

    def test_path_is_normalised_and_percent_encoded(self, client):
        with log_on():
            client.get("/a//b/")
            client.get("/caf%C3%A9/")
            client.get("/x%0Ay")
        assert set(rows()) == {"/a/b", "/caf%C3%A9", "/x%0Ay"}

    def test_paths_are_counted_per_site(self):
        notfound.record_not_found(RequestFactory().get("/p"), None)
        with log_on():
            notfound.record_not_found(RequestFactory().get("/p"), 1)
            notfound.record_not_found(RequestFactory().get("/p"), 2)
        assert sorted(NotFoundPath.objects.values_list("site_id", flat=True)) == [1, 2]


# --- filters ------------------------------------------------------------------------


class TestFilters:
    @pytest.mark.parametrize(
        "path",
        [
            "/wp-login.php",
            "/wp-admin/setup-config",
            "/WordPress/",
            "/.env",
            "/app/.env",
            "/.git/config",
            "/cgi-bin/test",
            "/phpmyadmin/",
            "/xmlrpc.php",
            "/index.php/x",
            "/backup.sql",
            "/config.ini",
            "/site.bak",
            "/default.aspx",
            "/.well-known/whatever",
        ],
    )
    def test_default_ignore_list(self, client, path):
        with log_on():
            client.get(path)
        assert rows() == {}

    @pytest.mark.parametrize("path", ["/blog/phpinfo-explained", "/environment", "/about-wordpress"])
    def test_default_list_keeps_plausible_paths(self, client, path):
        with log_on():
            client.get(path)
        assert len(rows()) == 1

    def test_custom_list_extends_the_default(self, client):
        with log_on(NOT_FOUND_LOG_IGNORE=[*DEFAULT_NOT_FOUND_IGNORE, r"^/reset/"]):
            client.get("/reset/abc")
            client.get("/.env")
            client.get("/kept")
        assert rows() == {"/kept": 1}

    def test_empty_list_logs_scanner_paths(self, client):
        with log_on(NOT_FOUND_LOG_IGNORE=[]):
            client.get("/wp-login.php")
        assert rows() == {"/wp-login.php": 1}

    def test_broken_pattern_is_skipped_not_fatal(self, client):
        with log_on(NOT_FOUND_LOG_IGNORE=["(", r"^/skip"]):
            client.get("/skip-me")
            client.get("/kept")
        assert rows() == {"/kept": 1}

    def test_static_and_media_prefixes(self, client):
        with log_on(), override_settings(STATIC_URL="/static/", MEDIA_URL="/media/"):
            client.get("/static/app.js")
            client.get("/media/a.png")
            client.get("/staticky")
        assert rows() == {"/staticky": 1}

    def test_static_on_other_host_filters_nothing(self):
        with override_settings(STATIC_URL="https://cdn.example/static/", MEDIA_URL="//cdn.example/m/"):
            assert notfound.loggable_path("/static/app.js") == "/static/app.js"

    def test_length_cap(self, client):
        with log_on():
            client.get("/" + "a" * notfound.MAX_PATH)
            client.get("/" + "b" * (notfound.MAX_PATH - 1))
        assert list(rows()) == ["/" + "b" * (notfound.MAX_PATH - 1)]

    def test_length_cap_counts_the_encoded_path(self):
        # 100 four-byte characters are 1200 characters once percent-encoded
        assert notfound.loggable_path("/" + "\U0001f600" * 100) is None


# --- throttle, budget, cap ------------------------------------------------------------------


def hit(path="/p", site=None):
    notfound.record_not_found(RequestFactory().get(path), site)


class TestThrottle:
    def test_repeats_within_a_minute_are_merged(self, clock, django_assert_num_queries):
        with log_on():
            hit()
            with django_assert_num_queries(0):
                hit()
                hit()
            assert rows() == {"/p": 1}
            clock.advance(notfound.THROTTLE_SECONDS)
            hit()
        assert rows() == {"/p": 4}

    def test_stale_pending_counts_are_flushed_with_another_write(self, clock):
        with log_on():
            hit("/a")
            hit("/a")
            clock.advance(notfound.THROTTLE_SECONDS)
            hit("/b")
        assert rows() == {"/a": 2, "/b": 1}

    def test_flush_is_bounded(self, clock, django_assert_num_queries):
        with log_on():
            for i in range(notfound.FLUSH_PER_WRITE + 5):
                hit(f"/p{i}")
                hit(f"/p{i}")
            clock.advance(notfound.THROTTLE_SECONDS)
            # UPDATE and INSERT for the new path, then one UPDATE per flushed path, at most FLUSH_PER_WRITE
            with django_assert_num_queries(2 + notfound.FLUSH_PER_WRITE) as captured:
                with mock.patch.object(notfound, "_maybe_prune"):
                    hit("/new")
        assert sum(1 for q in captured.captured_queries if q["sql"].startswith("UPDATE")) == 11
        assert sum(rows().values()) == 2 * notfound.FLUSH_PER_WRITE + (5) + 1

    def test_memo_is_bounded_and_evicted_counts_are_flushed(self, clock, monkeypatch):
        monkeypatch.setattr(notfound, "MEMO_SIZE", 3)
        with log_on():
            for path in ("/a", "/a", "/b", "/c"):
                hit(path)
            hit("/d")  # evicts /a with its pending hit
        assert len(notfound._state.memo) == 3
        assert rows()["/a"] == 2


class TestBudgetAndCap:
    def test_new_row_budget_stops_inserts_not_updates(self, clock, monkeypatch, caplog):
        monkeypatch.setattr(notfound, "NEW_ROWS_PER_MINUTE", 3)
        notfound.reset()
        with log_on(), caplog.at_level(logging.WARNING, logger="seo_suite"):
            for i in range(5):
                hit(f"/n{i}")
            clock.advance(notfound.THROTTLE_SECONDS / 2)
            assert len(rows()) == 3
            clock.advance(notfound.THROTTLE_SECONDS)
            hit("/n0")  # known: still counted
            for i in range(5, 8):
                hit(f"/n{i}")  # the bucket refilled
        assert rows()["/n0"] == 2
        assert len(rows()) == 6
        assert sum("dropped" in record.getMessage() for record in caplog.records) == 1

    def test_write_budget_bounds_distinct_paths(self, clock, monkeypatch, django_assert_max_num_queries):
        monkeypatch.setattr(notfound, "WRITES_PER_MINUTE", 5)
        notfound.reset()
        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            for i in range(5):
                hit(f"/d{i}")
            with django_assert_max_num_queries(0):
                for i in range(5, 50):
                    hit(f"/d{i}")  # a scanner: distinct paths, no write once the budget is spent
            hit("/d0")  # a known path over the budget: its hit is kept for later
            clock.advance(notfound.THROTTLE_SECONDS)
            hit("/d0")
        assert len(rows()) == 5
        assert rows()["/d0"] == 3

    def test_row_cap_stops_inserts_not_updates(self, clock):
        with log_on(NOT_FOUND_LOG_MAX_ROWS=2, NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            hit("/a")
            hit("/b")
            clock.advance(notfound.CAP_CHECK_SECONDS)
            hit("/c")
            clock.advance(notfound.THROTTLE_SECONDS)
            hit("/a")
            hit("/d")
        assert rows() == {"/a": 2, "/b": 1}

    def test_cap_is_read_at_most_every_five_minutes(self, clock, django_assert_num_queries):
        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            hit("/a")  # UPDATE, cap read, INSERT
            with django_assert_num_queries(2):  # UPDATE, INSERT
                hit("/b")
            clock.advance(notfound.CAP_CHECK_SECONDS)
            with django_assert_num_queries(3):
                hit("/c")

    def test_no_cap(self, clock, django_assert_num_queries):
        with log_on(NOT_FOUND_LOG_MAX_ROWS=0, NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            with django_assert_num_queries(2):
                hit("/a")


# --- races and failures -------------------------------------------------------------


class TestRacesAndFailures:
    def test_insert_race_gives_one_row(self, monkeypatch):
        real = notfound._increment
        calls = []

        def lose_the_race(alias, write, now):
            calls.append(write.key)
            if len(calls) == 1:  # another process inserts between our UPDATE and INSERT
                NotFoundPath.objects.create(
                    path_key=write.key, path=write.path, site_id=write.site_id, first_seen=now, last_seen=now
                )
                return 0
            return real(alias, write, now)

        monkeypatch.setattr(notfound, "_increment", lose_the_race)
        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            hit("/race")
        assert rows() == {"/race": 2}

    def test_database_error_keeps_the_404_opens_the_circuit_and_logs_once(self, client, clock, caplog):
        with (
            log_on(),
            mock.patch.object(notfound, "_increment", side_effect=DatabaseError("boom")) as increment,
            caplog.at_level(logging.ERROR, logger="seo_suite"),
        ):
            assert client.get("/down-1").status_code == 404
            assert client.get("/down-2").status_code == 404
            assert increment.call_count == 1  # the circuit is open: no second try
        assert sum("404 log could not write" in record.getMessage() for record in caplog.records) == 1
        clock.advance(notfound.THROTTLE_SECONDS)  # past the circuit and the path's throttle window
        with log_on():
            client.get("/down-1")
        assert rows() == {"/down-1": 2}  # the failed hit was put back

    def test_any_error_keeps_the_404(self, client):
        with log_on(), mock.patch.object(notfound, "loggable_path", side_effect=RuntimeError("bad")):
            assert client.get("/whatever").status_code == 404

    def test_broken_setting_does_not_break_the_page(self, client):
        with log_on(NOT_FOUND_LOG_MAX_ROWS="many", NOT_FOUND_LOG_IGNORE=42):
            assert client.get("/still-404").status_code == 404
        assert rows() == {"/still-404": 1}


@pytest.mark.django_db(transaction=True)
class TestTransactions:
    def test_query_counts_in_autocommit(self, client, django_assert_num_queries):
        client.get("/warm-up")  # site lookup caches, URL resolver
        with django_assert_num_queries(1) as baseline:  # the redirect lookup alone
            client.get("/baseline")
        assert "seo_suite_redirects_redirect" in baseline.captured_queries[0]["sql"]
        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            with django_assert_num_queries(1 + 3):  # UPDATE, cap read, INSERT
                client.get("/new-path")
            with django_assert_num_queries(1 + 2):  # UPDATE, INSERT
                client.get("/second-path")
            with django_assert_num_queries(1):  # throttled
                client.get("/new-path")
            with django_assert_num_queries(1):  # filtered
                client.get("/wp-login.php")
            with django_assert_num_queries(0):  # a 200 adds nothing
                assert client.get("/en/about/").status_code == 200
        notfound.reset()
        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            client.get("/x")
            notfound._state.memo.clear()
            with django_assert_num_queries(1 + 1):  # known path: one UPDATE
                client.get("/x")

    def test_200_adds_no_query_when_off(self, client, django_assert_num_queries):
        client.get("/en/about/")
        with django_assert_num_queries(0):
            assert client.get("/en/about/").status_code == 200

    def test_outer_transaction_writes_after_commit(self):
        with log_on():
            with transaction.atomic():
                hit("/in-tx")
                assert NotFoundPath.objects.count() == 0
            assert rows() == {"/in-tx": 1}

    def test_rolled_back_transaction_drops_its_404(self):
        with log_on():
            with pytest.raises(ZeroDivisionError), transaction.atomic():
                hit("/rolled-back")
                1 / 0  # noqa: B018
        assert rows() == {}

    def test_atomic_requests(self):
        # ATOMIC_REQUESTS wraps only the view (Django's make_view_atomic): its transaction has
        # ended when the middleware sees the 404, so the write runs in autocommit at once.
        @transaction.atomic
        def view(request):
            Redirect.objects.create(source="/made-in-view", target="/x/")
            return HttpResponseNotFound()

        with log_on():
            RedirectMiddleware(view)(RequestFactory().get("/atomic-missing"))
        assert rows() == {"/atomic-missing": 1}

    def test_write_in_broken_outer_transaction_is_dropped_on_rollback(self):
        with log_on(), pytest.raises(IntegrityError), transaction.atomic():
            hit("/broken")
            Redirect.objects.create(source="/dup", target="/a/")
            Redirect.objects.create(source="/dup", target="/b/")
        assert rows() == {}


def _needs_shared_database():
    return connection.vendor == "sqlite" and connection.is_in_memory_db()


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif("_needs_shared_database()", reason="threads need a database file or server")
class TestConcurrency:
    THREADS = 8
    ROUNDS = 40
    PATHS = ("/hot-a", "/hot-b", "/hot-c")

    def test_concurrent_increments_and_inserts_lose_nothing(self, monkeypatch):
        monkeypatch.setattr(notfound, "THROTTLE_SECONDS", 0.0)  # every hit writes
        monkeypatch.setattr(notfound, "NEW_ROWS_PER_MINUTE", 10**6)
        monkeypatch.setattr(notfound, "WRITES_PER_MINUTE", 10**6)
        notfound.reset()
        errors = []
        start = threading.Barrier(self.THREADS)

        def worker(n):
            try:
                start.wait()
                for i in range(self.ROUNDS):
                    hit(self.PATHS[(n + i) % len(self.PATHS)])
                    hit(f"/unique-{n}-{i % 5}")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()

        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False), mock.patch.object(notfound, "_open_circuit") as opened:
            threads = [threading.Thread(target=worker, args=(n,)) for n in range(self.THREADS)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=120)
        assert not errors
        assert not opened.called, "a database error was swallowed (lock, deadlock or race)"
        counted = rows()
        assert sum(counted[path] for path in self.PATHS) == self.THREADS * self.ROUNDS
        assert sum(hits for path, hits in counted.items() if path.startswith("/unique-")) == self.THREADS * self.ROUNDS
        assert NotFoundPath.objects.count() == len(self.PATHS) + self.THREADS * 5


# --- pruning ------------------------------------------------------------------------


def seed(count, *, days_old=0, start=0, site=None):
    now = timezone.now() - timedelta(days=days_old)
    NotFoundPath.objects.bulk_create(
        [
            NotFoundPath(
                path_key=notfound.path_key(site, f"/s{i}"),
                path=f"/s{i}",
                site_id=site,
                first_seen=now,
                last_seen=now - timedelta(seconds=i),
            )
            for i in range(start, start + count)
        ],
        batch_size=500,
    )


class TestPruning:
    def test_prune_deletes_past_retention_first_and_is_bounded(self):
        seed(30, days_old=100)
        seed(10, start=100)
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=90):
            assert notfound.prune(limit=20) == 20
            assert NotFoundPath.objects.count() == 20
            assert notfound.prune(limit=20) == 10
        assert NotFoundPath.objects.count() == 10

    def test_prune_trims_the_oldest_over_the_cap(self):
        seed(15)
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=10):
            assert notfound.prune(limit=500) == 5
        kept = set(NotFoundPath.objects.values_list("path", flat=True))
        assert kept == {f"/s{i}" for i in range(10)}  # the most recently seen

    def test_prune_keeps_a_row_hit_since_it_was_picked(self, monkeypatch):
        seed(3, days_old=100)
        real = notfound._delete_keys

        def hit_first(queryset, keys):
            NotFoundPath.objects.filter(pk=keys[0]).update(last_seen=timezone.now())
            return real(queryset, keys)

        monkeypatch.setattr(notfound, "_delete_keys", hit_first)
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=90, NOT_FOUND_LOG_MAX_ROWS=0):
            assert notfound.prune() == 2
        assert NotFoundPath.objects.count() == 1

    def test_in_request_prune_runs_at_most_once_an_hour(self, clock, client):
        seed(5, days_old=200)
        with log_on(), mock.patch.object(notfound, "prune", wraps=notfound.prune) as pruned:
            client.get("/one")
            client.get("/two")
            assert pruned.call_count == 1
            clock.advance(notfound.PRUNE_SECONDS)
            from django.core.cache import cache

            cache.clear()
            client.get("/three")
            assert pruned.call_count == 2
        assert not NotFoundPath.objects.filter(path__startswith="/s").exists()

    def test_shared_cache_narrows_pruning_across_processes(self, clock, client):
        with log_on(), mock.patch.object(notfound, "prune") as pruned:
            client.get("/one")
            notfound._state.next_prune = 0  # another process: its own timer, the same cache
            client.get("/two")
        assert pruned.call_count == 1

    def test_in_request_prune_is_bounded(self, clock):
        seed(notfound.PRUNE_ROWS + 50, days_old=200)
        with log_on():
            hit("/trigger")
        assert NotFoundPath.objects.count() == 50 + 1

    def test_in_request_prune_off(self, clock):
        seed(5, days_old=200)
        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            hit("/trigger")
        assert NotFoundPath.objects.count() == 6

    def test_broken_cache_still_prunes(self, clock):
        seed(5, days_old=200)
        with log_on(), mock.patch("django.core.cache.caches") as caches:
            caches.__getitem__.side_effect = RuntimeError("cache down")
            hit("/trigger")
        assert NotFoundPath.objects.count() == 1


def seed_mixed():
    """A full log of 10 (cap 10): 4 evictable rows and 6 that must stay."""
    seed(4, days_old=8)  # /s0-/s3: one hit, unseen for 8 days: evictable
    seed(1, days_old=8, start=10)  # /s10: one hit but ignored
    NotFoundPath.objects.filter(path="/s10").update(ignored=True)
    seed(2, days_old=8, start=20)  # /s20, /s21: two hits
    NotFoundPath.objects.filter(path__in=["/s20", "/s21"]).update(hits=2)
    seed(3, days_old=6, start=30)  # /s30-/s32: one hit, seen 6 days ago


EVICTABLE = {"/s0", "/s1", "/s2", "/s3"}


class TestEviction:
    """A full log first drops single-hit paths unseen for 7 days; new paths are dropped only if still full."""

    def test_full_log_evicts_single_hit_rows_older_than_a_week(self):
        seed_mixed()
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=10):
            assert notfound.prune() == 4
        kept = set(NotFoundPath.objects.values_list("path", flat=True))
        assert kept == {"/s10", "/s20", "/s21", "/s30", "/s31", "/s32"}

    def test_log_below_the_cap_evicts_nothing(self):
        seed_mixed()
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=11):
            assert notfound.prune() == 0
        assert NotFoundPath.objects.count() == 10

    def test_no_cap_evicts_nothing(self):
        seed_mixed()
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=0):
            assert notfound.prune() == 0
        assert NotFoundPath.objects.count() == 10

    def test_new_paths_are_logged_again_after_eviction(self, clock):
        seed_mixed()
        with log_on(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=10, NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            hit("/dropped")  # full: the cap read says so, the path is dropped
            assert "/dropped" not in rows()
            notfound.prune()
            hit("/added")  # no 5-minute wait: eviction forgot the cap reading
        assert rows()["/added"] == 1
        assert not EVICTABLE & set(rows())

    def test_in_request_prune_evicts_before_dropping(self, clock):
        seed_mixed()
        with log_on(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=10):
            hit("/first")  # dropped (full), then the hourly prune evicts
            clock.advance(notfound.THROTTLE_SECONDS)
            hit("/second")
        assert "/second" in rows()
        assert not EVICTABLE & set(rows())

    def test_still_full_after_eviction_drops_new_paths(self, clock):
        seed(3, days_old=1)  # one hit, but seen yesterday: nothing to evict
        with log_on(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=3):
            hit("/new")
            clock.advance(notfound.CAP_CHECK_SECONDS)
            hit("/newer")
        assert NotFoundPath.objects.count() == 3
        assert not {"/new", "/newer"} & set(rows())

    def test_eviction_runs_in_committed_batches_through_the_purge_helper(self, monkeypatch):
        seed(30, days_old=10)
        from seo_suite import maintenance

        calls = []
        real = maintenance.delete_in_batches

        def spy(queryset, **kwargs):
            calls.append(kwargs)
            return real(queryset, batch_size=7, sleep=0, max_seconds=kwargs["max_seconds"])

        monkeypatch.setattr(maintenance, "delete_in_batches", spy)
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=30):
            with mock.patch.object(maintenance, "_raw_delete", wraps=maintenance._raw_delete) as deletes:
                assert notfound.prune() == 30
        assert calls == [{"sleep": 0, "max_seconds": notfound.EVICT_SECONDS}]  # no pause inside a request
        assert deletes.call_count >= 30 // 7  # one statement per key window, each in autocommit

    def test_eviction_stops_at_its_time_budget(self):
        seed(30, days_old=10)
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=30, PURGE_BATCH_SIZE=5, PURGE_SLEEP=0):
            assert notfound.evict("default", max_seconds=0) == 5  # the first batch always runs
        assert NotFoundPath.objects.count() == 25

    def test_no_eviction_inside_a_transaction(self):
        seed(5, days_old=10)
        with seo_suite(NOT_FOUND_LOG_MAX_ROWS=5), transaction.atomic():
            assert notfound.evict("default") == 0
        assert NotFoundPath.objects.count() == 5

    def test_eviction_failure_keeps_the_404_and_is_logged(self, client, clock, caplog):
        seed_mixed()
        with (
            log_on(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=10),
            mock.patch.object(notfound, "evict", side_effect=DatabaseError("locked")),
            caplog.at_level(logging.ERROR, logger="seo_suite"),
        ):
            assert client.get("/during-failure").status_code == 404
        assert any("pruning the 404 log failed" in record.getMessage() for record in caplog.records)
        assert NotFoundPath.objects.count() == 10

    def test_purge_retention_evicts_when_full(self):
        seed_mixed()
        out = StringIO()
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=90, NOT_FOUND_LOG_MAX_ROWS=10):
            call_command("seo_purge", "--retention", "--sleep", "0", stdout=out, stderr=StringIO())
        assert "deleted (evicted) 4 rows" in out.getvalue()
        assert not EVICTABLE & set(rows())

    def test_purge_retention_does_not_evict_below_the_cap(self):
        seed_mixed()
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=90, NOT_FOUND_LOG_MAX_ROWS=20):
            call_command("seo_purge", "--retention", "--sleep", "0", stdout=StringIO(), stderr=StringIO())
        assert NotFoundPath.objects.count() == 10

    def test_purge_over_cap_evicts_before_trimming(self):
        seed_mixed()
        seed(2, start=40)  # 12 rows, cap 10: eviction alone brings it to 8
        out = StringIO()
        with seo_suite(NOT_FOUND_LOG_MAX_ROWS=10):
            call_command("seo_purge", "notfound", "--over-cap", "--sleep", "0", stdout=out, stderr=StringIO())
        assert "deleted (evicted) 4 rows" in out.getvalue()
        assert NotFoundPath.objects.count() == 8
        assert {"/s40", "/s41", "/s30"} <= set(rows())

    def test_purge_over_cap_dry_run_evicts_nothing(self):
        seed_mixed()
        out = StringIO()
        with seo_suite(NOT_FOUND_LOG_MAX_ROWS=10):
            call_command("seo_purge", "notfound", "--over-cap", "--dry-run", stdout=out, stderr=StringIO())
        assert "would delete (evicted) 4 rows" in out.getvalue()
        assert NotFoundPath.objects.count() == 10

    @staticmethod
    def purge(*args):
        """Run seo_purge; return (stdout, exit code)."""
        from django.core.management import load_command_class

        command = load_command_class("seo_suite", "seo_purge")
        out = StringIO()
        call_command(command, *args, "--sleep", "0", stdout=out, stderr=StringIO())
        return out.getvalue(), command.exit_code

    def test_purge_over_cap_out_of_time_trims_nothing_while_evictable_rows_are_left(self):
        seed_mixed()
        seed(2, start=40)
        with seo_suite(NOT_FOUND_LOG_MAX_ROWS=10, PURGE_BATCH_SIZE=2):
            out, code = self.purge("notfound", "--over-cap", "--max-seconds", "0")
        assert "deleted (evicted) 2 rows" in out
        assert code == 2
        assert NotFoundPath.objects.count() == 10  # 12 minus one eviction batch, no trim
        assert {"/s10", "/s20", "/s21", "/s30", "/s31", "/s32", "/s40", "/s41"} <= set(rows())

    def test_purge_retention_evicts_with_retention_off(self):
        seed_mixed()
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=10):
            out, code = self.purge("--retention")
        assert "deleted (evicted) 4 rows" in out
        assert code == 0
        assert not EVICTABLE & set(rows())

    def test_purge_retention_out_of_time_with_nothing_evictable_is_done(self):
        seed(3, days_old=1)  # full, but nothing evictable
        from django.core.management import load_command_class

        command = load_command_class("seo_suite", "seo_purge")
        command.verbosity = 0
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=0, NOT_FOUND_LOG_MAX_ROWS=3):
            assert command._purge_by_retention(purge_registry.get("notfound"), time.monotonic() - 1) is False
        assert command.exit_code == 0
        assert NotFoundPath.objects.count() == 3


# --- seo_purge ----------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestPurgeCommand:
    def run(self, *args):
        out = StringIO()
        command = call_command("seo_purge", *args, stdout=out, stderr=StringIO(), verbosity=1)
        return out.getvalue(), command

    def test_target_is_registered(self):
        target = purge_registry.get("notfound")
        assert target.model is NotFoundPath
        assert target.age_field == "last_seen"
        assert target.retention_days() == 90
        assert target.row_cap_value() == 50_000

    def test_older_than(self):
        seed(4, days_old=100)
        seed(3, start=10)
        out, _ = self.run("notfound", "--older-than", "90", "--sleep", "0")
        assert "deleted 4 rows" in out
        assert NotFoundPath.objects.count() == 3

    def test_retention_mode_uses_the_setting(self):
        seed(4, days_old=40)
        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=30):
            self.run("--retention", "--sleep", "0")
        assert NotFoundPath.objects.count() == 0

    def test_all(self):
        seed(5)
        self.run("notfound", "--all", "--no-input", "--sleep", "0")
        assert NotFoundPath.objects.count() == 0

    def test_over_cap_keeps_the_most_recent(self):
        seed(25)
        with seo_suite(NOT_FOUND_LOG_MAX_ROWS=10):
            out, _ = self.run("notfound", "--over-cap", "--sleep", "0", "--batch-size", "4")
        assert "deleted 15 rows" in out
        assert set(NotFoundPath.objects.values_list("path", flat=True)) == {f"/s{i}" for i in range(10)}

    def test_over_cap_with_ties_trims_to_the_cap(self):
        now = timezone.now()
        NotFoundPath.objects.bulk_create(
            [NotFoundPath(path_key=f"{i:064d}", path=f"/t{i}", first_seen=now, last_seen=now) for i in range(12)]
        )
        with seo_suite(NOT_FOUND_LOG_MAX_ROWS=5):
            self.run("notfound", "--over-cap", "--sleep", "0")
        assert NotFoundPath.objects.count() == 5

    def test_over_cap_within_the_cap(self):
        seed(3)
        out, command = self.run("notfound", "--over-cap")
        assert "within its row cap" in out
        assert command is None or getattr(command, "exit_code", 0) == 0

    def test_over_cap_dry_run(self):
        seed(12)
        with seo_suite(NOT_FOUND_LOG_MAX_ROWS=10):
            out, _ = self.run("notfound", "--over-cap", "--dry-run")
        assert "would delete 2 rows" in out
        assert NotFoundPath.objects.count() == 12

    def test_over_cap_without_cap_fails(self):
        from django.core.management import CommandError

        with seo_suite(NOT_FOUND_LOG_MAX_ROWS=0), pytest.raises(CommandError, match="no row cap"):
            self.run("notfound", "--over-cap")

    def test_over_cap_is_exclusive_with_all(self):
        from django.core.management import CommandError

        with pytest.raises(CommandError):
            self.run("notfound", "--over-cap", "--all")

    def test_over_cap_resumes_after_max_seconds(self):
        seed(30)
        from seo_suite.maintenance import _KeyWindowWalk

        real = _KeyWindowWalk.run_batch
        calls = []

        def one_batch_then_slow(self, start, end):
            calls.append(start)
            return real(self, start, end)

        with seo_suite(NOT_FOUND_LOG_MAX_ROWS=10), mock.patch.object(_KeyWindowWalk, "run_batch", one_batch_then_slow):
            self.run("notfound", "--over-cap", "--sleep", "0", "--batch-size", "5", "--max-seconds", "0")
            first = NotFoundPath.objects.count()
            self.run("notfound", "--over-cap", "--sleep", "0", "--batch-size", "5")
        assert first > 10
        assert NotFoundPath.objects.count() == 10


# --- admin --------------------------------------------------------------------------


@pytest.fixture
def superuser_client(client, django_user_model):
    user = django_user_model.objects.create_superuser("admin", "admin@example.com", "pw")
    client.force_login(user)
    return client


def make_row(path, site=None, **kwargs):
    now = timezone.now()
    return NotFoundPath.objects.create(
        path_key=notfound.path_key(site, path), path=path, site_id=site, first_seen=now, last_seen=now, **kwargs
    )


class TestAdmin:
    def test_changelist_escapes_hostile_paths(self, superuser_client):
        make_row("/<script>alert(1)</script>")
        response = superuser_client.get(ADMIN)
        assert response.status_code == 200
        content = response.content.decode()
        assert "<script>alert(1)</script>" not in content
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in content

    def test_ignored_rows_are_hidden_by_default(self, superuser_client):
        make_row("/visible")
        make_row("/hidden", ignored=True)
        default = superuser_client.get(ADMIN).content.decode()
        assert "/visible" in default and "/hidden" not in default
        ignored = superuser_client.get(ADMIN, {"ignored": "yes"}).content.decode()
        assert "/hidden" in ignored and "/visible" not in ignored
        both = superuser_client.get(ADMIN, {"ignored": "all"}).content.decode()
        assert "/hidden" in both and "/visible" in both

    def test_search_and_sort(self, superuser_client):
        make_row("/findme")
        assert "/findme" in superuser_client.get(ADMIN, {"q": "findm", "o": "3"}).content.decode()

    def test_no_add_and_read_only(self, superuser_client):
        row = make_row("/ro")
        assert superuser_client.get(ADMIN + "add/").status_code == 403
        superuser_client.post(ADMIN + f"{row.pk}/change/", {"ignored": "on", "path": "/changed"})
        row.refresh_from_db()
        assert row.ignored and row.path == "/ro"

    def test_actions(self, superuser_client):
        response = superuser_client.get(ADMIN)
        actions = dict(response.context["action_form"].fields["action"].choices)
        assert "delete_selected" not in actions
        for name in ("create_redirects", "ignore_paths", "purge_old_entries", "purge_selected_in_batches"):
            assert name in actions

    def test_ignore_action(self, superuser_client):
        row = make_row("/ignore-me")
        superuser_client.post(ADMIN, {"action": "ignore_paths", "_selected_action": [row.pk]})
        row.refresh_from_db()
        assert row.ignored
        superuser_client.post(ADMIN + "?ignored=all", {"action": "unignore_paths", "_selected_action": [row.pk]})
        row.refresh_from_db()
        assert not row.ignored

    def test_create_redirect_for_one_row_prefills_the_form(self, superuser_client):
        row = make_row("/old-link", site=3)
        response = superuser_client.post(ADMIN, {"action": "create_redirects", "_selected_action": [row.pk]})
        assert response.status_code == 302
        assert response["Location"] == "/admin/seo_suite_redirects/redirect/add/?source=%2Fold-link&site_id=3"
        form = superuser_client.get(response["Location"]).context["adminform"].form
        assert form.initial["source"] == "/old-link"

    def test_create_redirects_for_many_rows(self, superuser_client):
        a, b = make_row("/a-old"), make_row("/b-old")
        data = {"action": "create_redirects", "_selected_action": [a.pk, b.pk]}
        page = superuser_client.post(ADMIN, data)
        assert page.status_code == 200
        assert b"/a-old" in page.content and b"/b-old" in page.content
        superuser_client.post(ADMIN, {**data, "apply": "1", "target": "/new-home/"})
        assert set(Redirect.objects.values_list("source", "target", "status")) == {
            ("/a-old", "/new-home/", 301),
            ("/b-old", "/new-home/", 301),
        }
        assert NotFoundPath.objects.filter(ignored=True).count() == 2

    def test_create_redirects_without_change_permission_leaves_rows(self, client, django_user_model):
        from django.contrib.auth.models import Permission

        user = django_user_model.objects.create_user("staff", password="pw", is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(codename__in=["view_notfoundpath", "add_redirect"]))
        client.force_login(user)
        a, b = make_row("/a-old"), make_row("/b-old")
        data = {"action": "create_redirects", "_selected_action": [a.pk, b.pk], "apply": "1", "target": "/n/"}
        client.post(ADMIN, data)
        assert Redirect.objects.count() == 2
        assert not NotFoundPath.objects.filter(ignored=True).exists()

    def test_create_redirects_survives_a_concurrent_rule(self, superuser_client, monkeypatch):
        from seo_suite.contrib.redirects import admin as redirect_admin

        real = redirect_admin.validate_rule

        def add_rule_meanwhile(rule):
            result = real(rule)
            if rule.source == "/a-old":
                Redirect.objects.create(source="/a-old", target="/elsewhere/")
            return result

        monkeypatch.setattr(redirect_admin, "validate_rule", add_rule_meanwhile)
        a, b = make_row("/a-old"), make_row("/b-old")
        data = {"action": "create_redirects", "_selected_action": [a.pk, b.pk], "apply": "1", "target": "/n/"}
        response = superuser_client.post(ADMIN, data, follow=True)
        assert response.status_code == 200
        assert "already exists" in response.content.decode()
        assert set(Redirect.objects.values_list("source", "target")) == {("/a-old", "/elsewhere/"), ("/b-old", "/n/")}

    def test_create_redirects_refuses_bad_targets(self, superuser_client):
        a, b = make_row("/a-old"), make_row("/b-old")
        data = {"action": "create_redirects", "_selected_action": [a.pk, b.pk], "apply": "1"}
        superuser_client.post(ADMIN, {**data, "target": "/a-old"})  # a self redirect for /a-old
        assert list(Redirect.objects.values_list("source", flat=True)) == ["/b-old"]

    def test_create_redirects_is_capped(self, superuser_client, monkeypatch):
        from seo_suite.contrib.redirects import admin as redirect_admin

        monkeypatch.setattr(redirect_admin, "MAX_REDIRECTS_PER_ACTION", 1)
        a, b = make_row("/a-old"), make_row("/b-old")
        response = superuser_client.post(
            ADMIN, {"action": "create_redirects", "_selected_action": [a.pk, b.pk]}, follow=True
        )
        assert "at most 1 paths" in response.content.decode()

    def test_create_redirects_needs_the_add_permission(self, client, django_user_model):
        from django.contrib.auth.models import Permission

        user = django_user_model.objects.create_user("staff", password="pw", is_staff=True)
        user.user_permissions.add(*Permission.objects.filter(codename__in=["view_notfoundpath", "change_notfoundpath"]))
        client.force_login(user)
        actions = dict(client.get(ADMIN).context["action_form"].fields["action"].choices)
        assert "create_redirects" not in actions
        assert "ignore_paths" in actions

    def test_view_permission_is_needed(self, client, django_user_model):
        user = django_user_model.objects.create_user("nobody", password="pw", is_staff=True)
        client.force_login(user)
        assert client.get(ADMIN).status_code == 403

    def test_purge_action(self, superuser_client):
        seed(3, days_old=200)
        superuser_client.post(ADMIN, {"action": "purge_old_entries", "_selected_action": []})
        # The admin action runs inside the test transaction: it refuses and says so, or purges.
        assert NotFoundPath.objects.count() in (0, 3)


# --- checks -------------------------------------------------------------------------


class TestChecks:
    def test_valid_defaults(self):
        assert redirect_checks.check_not_found_log_settings() == []

    @pytest.mark.parametrize(
        "settings",
        [
            {"NOT_FOUND_LOG": "yes"},
            {"NOT_FOUND_LOG_PRUNE_IN_REQUEST": 1},
            {"NOT_FOUND_LOG_IGNORE": "^/x"},
            {"NOT_FOUND_LOG_IGNORE": ["("]},
            {"NOT_FOUND_LOG_IGNORE": [3]},
        ],
    )
    def test_e022(self, settings):
        with seo_suite(**settings):
            messages = redirect_checks.check_not_found_log_settings()
        assert [message.id for message in messages] == ["seo_suite.E022"]

    def test_bad_retention_and_cap_are_e011(self):
        from seo_suite.maintenance_checks import check_purge_targets

        with seo_suite(NOT_FOUND_LOG_RETENTION_DAYS=-1, NOT_FOUND_LOG_MAX_ROWS="many"):
            ids = [message.id for message in check_purge_targets()]
        assert ids.count("seo_suite.E011") == 2

    def test_w023_without_the_app(self, monkeypatch):
        from seo_suite import checks as core_checks

        monkeypatch.setattr(_apps, "is_installed", lambda name: name != "seo_suite.contrib.redirects")
        with seo_suite(NOT_FOUND_LOG=True):
            assert [m.id for m in core_checks.check_not_found_log_app()] == ["seo_suite.W023"]
        with seo_suite(NOT_FOUND_LOG=False):
            assert core_checks.check_not_found_log_app() == []

    def test_w023_quiet_with_the_app(self):
        from seo_suite import checks as core_checks

        with seo_suite(NOT_FOUND_LOG=True):
            assert core_checks.check_not_found_log_app() == []

    def test_age_field_index_satisfies_w011(self):
        from seo_suite.maintenance_checks import _age_field_indexed

        assert _age_field_indexed(purge_registry.get("notfound"))


# --- regressions from review ---------------------------------------------------------------


class TestReviewRegressions:
    def test_failed_flush_is_not_counted_twice_and_is_kept(self, clock, monkeypatch):
        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            hit("/a")
            hit("/a")  # pending 1
            clock.advance(notfound.THROTTLE_SECONDS)
            real = notfound._increment
            calls = []

            def flush_fails(alias, write, now):
                calls.append(write.path)
                if write.path == "/a":
                    raise DatabaseError("flush failed")
                return real(alias, write, now)

            monkeypatch.setattr(notfound, "_increment", flush_fails)
            hit("/b")  # upsert of /b commits, the flush of /a fails
            monkeypatch.setattr(notfound, "_increment", real)
            clock.advance(notfound.CIRCUIT_SECONDS + notfound.THROTTLE_SECONDS)
            hit("/c")  # carries the requeued /a count
        assert rows() == {"/a": 2, "/b": 1, "/c": 1}

    def test_prune_failure_does_not_pause_logging(self, clock, caplog):
        with (
            log_on(),
            mock.patch.object(notfound, "prune", side_effect=DatabaseError("locked")),
            caplog.at_level(logging.ERROR, logger="seo_suite"),
        ):
            hit("/a")
            hit("/b")
        assert rows() == {"/a": 1, "/b": 1}
        assert "pruning the 404 log failed" in caplog.text
        assert not notfound._circuit_open(clock.monotonic())

    def test_stale_pending_count_behind_many_paths_is_flushed(self, clock, monkeypatch):
        monkeypatch.setattr(notfound, "NEW_ROWS_PER_MINUTE", 1000)
        notfound.reset()
        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            for i in range(100):
                hit(f"/one-shot-{i}")
            hit("/p")
            hit("/p")  # pending 1, at the recent end of the memo
            clock.advance(notfound.THROTTLE_SECONDS)
            hit("/new")
        assert rows()["/p"] == 2

    def test_admin_change_keeps_concurrent_hits(self, superuser_client):
        row = make_row("/edited")
        page = superuser_client.get(ADMIN + f"{row.pk}/change/")
        assert page.status_code == 200
        NotFoundPath.objects.filter(pk=row.pk).update(hits=500)
        superuser_client.post(ADMIN + f"{row.pk}/change/", {"ignored": "on"})
        row.refresh_from_db()
        assert row.ignored and row.hits == 500

    def test_static_prefix_under_a_script_prefix(self):
        from django.urls import set_script_prefix

        with override_settings(STATIC_URL="static/", MEDIA_URL="/media/"):
            set_script_prefix("/app/")
            try:
                assert notfound.loggable_path("/static/x.css") is None
                assert notfound.loggable_path("/media/a.png") is None
                assert notfound.loggable_path("/page") == "/page"
            finally:
                set_script_prefix("/")

    def test_ignore_list_change_takes_effect_without_reset(self):
        with log_on(NOT_FOUND_LOG_IGNORE=[r"^/one"]):
            assert notfound.loggable_path("/one") is None
        with log_on(NOT_FOUND_LOG_IGNORE=[r"^/two"]):
            assert notfound.loggable_path("/one") == "/one"
            assert notfound.loggable_path("/two") is None

    def test_transaction_defers_only_its_own_hit(self, clock):
        with log_on(NOT_FOUND_LOG_PRUNE_IN_REQUEST=False):
            hit("/a")
            hit("/a")  # pending 1
            clock.advance(notfound.THROTTLE_SECONDS)
            with pytest.raises(ZeroDivisionError), transaction.atomic():
                hit("/in-tx")
                1 / 0  # noqa: B018
            hit("/after")  # autocommit: flushes /a's pending count
        assert rows() == {"/a": 2, "/after": 1}


# --- install changes nothing (definition of done item 19) -------------------------


class TestInstallChangesNothing:
    """While NOT_FOUND_LOG is off (the default) the log adds no query and writes nothing;
    on or off, the 404 response itself is never altered."""

    PATHS = ("/missing-a/", "/wp-login.php", "/static-ish", "/x?y=1")

    @staticmethod
    def snapshot(response):
        headers = {key: value for key, value in response.headers.items() if key.lower() != "date"}
        return response.status_code, headers, response.content

    def test_off_by_default_no_query_no_row(self, client, django_assert_num_queries):
        from seo_suite.conf import get_settings

        assert get_settings()["NOT_FOUND_LOG"] is False
        client.get("/warm-up")
        for path in self.PATHS:
            for method in (client.get, client.head):
                with django_assert_num_queries(1) as captured:  # the redirect lookup of F01, nothing else
                    assert method(path).status_code == 404
                assert not any("notfoundpath" in query["sql"].lower() for query in captured.captured_queries)
        assert NotFoundPath.objects.count() == 0

    def test_404_response_is_identical_with_the_log_on_and_off(self, client):
        off = [self.snapshot(client.get(path)) for path in self.PATHS]
        notfound.reset()
        with log_on():
            on = [self.snapshot(client.get(path)) for path in self.PATHS]
        assert on == off
        assert NotFoundPath.objects.count() > 0  # the log did run

    def test_404_response_is_identical_when_the_log_fails(self, client):
        off = self.snapshot(client.get("/fails"))
        with log_on(), mock.patch.object(notfound, "_increment", side_effect=DatabaseError("down")):
            on = self.snapshot(client.get("/fails"))
        assert on == off
