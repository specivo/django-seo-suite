"""IndexNow queue (``seo_suite.contrib.indexnow``): enqueue on commit, claim and send, admin, purge.

No test reaches the network: requests go through ``FakeOpener``; the autouse
``_no_network`` fixture (tests/conftest.py) refuses any other socket.
"""

import datetime
import threading
import time
from io import StringIO

import pytest
from django.apps import apps as django_apps
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

if not django_apps.is_installed("seo_suite.contrib.indexnow"):
    pytest.skip("seo_suite.contrib.indexnow is not installed", allow_module_level=True)

from seo_suite.contrib.indexnow import enqueue as enqueue_module  # noqa: E402
from seo_suite.contrib.indexnow import sending  # noqa: E402
from seo_suite.contrib.indexnow.enqueue import connected_models, dedupe_key, enqueue_object, enqueue_url  # noqa: E402
from seo_suite.contrib.indexnow.models import PendingUrl  # noqa: E402
from seo_suite.contrib.indexnow.sending import Outcome, send, send_batch  # noqa: E402
from seo_suite.indexnow import client as client_module  # noqa: E402
from seo_suite.maintenance import purge_registry  # noqa: E402
from seo_suite.sitemaps import SeoSitemap  # noqa: E402
from tests.indexnow_helpers import HOST, KEY, FakeOpener, indexnow_settings  # noqa: E402
from tests.testapp.models import Article, Event  # noqa: E402

pytestmark = pytest.mark.django_db

SECRET = "k7f3q9x2m4p8r1t6w3z5"


class PublishedSitemap(SeoSitemap):
    def items(self):
        return Article.objects.exclude(slug__startswith="draft")


class EventSitemap(SeoSitemap):
    def items(self):
        return Event.objects.all()


@pytest.fixture
def opener(monkeypatch):
    fake = FakeOpener()
    monkeypatch.setattr(client_module, "OPENER", fake)
    return fake


@pytest.fixture
def on(settings, opener):
    settings.SEO_SUITE = indexnow_settings({**settings.SEO_SUITE, "SITEMAPS": {"articles": PublishedSitemap}})
    return opener


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    """Run on-commit callbacks as the test's transaction would on commit."""

    def run(fn, *args, **kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            return fn(*args, **kwargs)

    return run


def _noindex(monkeypatch):
    from seo_suite.metadata import SeoMetadata

    def get_seo_metadata(self, context=None):
        return SeoMetadata.partial(robots="noindex") if self.slug.startswith("noidx") else SeoMetadata.partial()

    monkeypatch.setattr(Article, "get_seo_metadata", get_seo_metadata, raising=False)


def _create(commit, *slugs):
    return [commit(Article.objects.create, title=slug, slug=slug) for slug in slugs]


def _row(**fields):
    key = fields.pop("key", None) or dedupe_key("test", str(PendingUrl.objects.count()), str(time.monotonic()))
    return PendingUrl.objects.create(dedupe_key=key, **fields)


def _section_row(article, **fields):
    return _row(
        key=dedupe_key("articles", "testapp.article", str(article.pk)),
        section="articles",
        object_label="testapp.article",
        object_pk=str(article.pk),
        **fields,
    )


# -- off by default ------------------------------------------------------------------------------------
class TestOffByDefault:
    def test_nothing_connected_or_queued(self, settings, commit, opener):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": {"articles": PublishedSitemap}}
        assert connected_models() == {}
        _create(commit, "a")
        assert PendingUrl.objects.count() == 0 and opener.requests == []

    def test_send_not_configured(self, opener):
        report = send()
        assert report.outcome is Outcome.NOT_CONFIGURED and report.exit_code == 1 and opener.requests == []

    def test_installed_app_with_no_key_is_silent(self):
        from seo_suite.checks import ALL_CHECKS

        messages = [m for check in ALL_CHECKS for m in check() if "INDEXNOW" in m.msg or "IndexNow" in m.msg]
        assert messages == []


# -- enqueue ------------------------------------------------------------------------------------------------
class TestEnqueue:
    def test_save_queues_one_row_on_commit(self, on, commit):
        (article,) = _create(commit, "a")
        row = PendingUrl.objects.get()
        assert (row.section, row.object_label, row.object_pk, row.url) == (
            "articles",
            "testapp.article",
            str(article.pk),
            None,
        )
        assert on.requests == []

    def test_not_before_commit(self, on, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            Article.objects.create(title="a", slug="a")
            assert PendingUrl.objects.count() == 0
        assert len(callbacks) == 1 and PendingUrl.objects.count() == 0

    def test_duplicate_saves_one_row(self, on, commit):
        (article,) = _create(commit, "a")
        commit(article.save)
        commit(article.save)
        assert PendingUrl.objects.count() == 1

    def test_save_cost_one_insert_and_no_network(self, on, settings, commit, monkeypatch):
        """With IndexNow on, a save adds exactly one query (the insert, after commit) and no request."""
        monkeypatch.setattr(client_module, "OPENER", None)  # a real request would hit the network guard
        (article,) = _create(commit, "a")
        PendingUrl.objects.all().delete()
        with CaptureQueriesContext(connection) as with_feature:
            commit(article.save)
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXNOW": {}}
        with CaptureQueriesContext(connection) as without:
            commit(article.save)
        # The test's own transaction makes the insert take a savepoint; a real on-commit insert runs outside one.
        queries = [q for q in with_feature.captured_queries if "SAVEPOINT" not in q["sql"].upper()]
        assert len(queries) == len(without) + 1
        assert "INSERT" in queries[-1]["sql"].upper()

    def test_insert_runs_after_the_save_transaction(self, on, django_capture_on_commit_callbacks):
        with CaptureQueriesContext(connection) as queries:
            with django_capture_on_commit_callbacks(execute=False) as callbacks:
                Article.objects.create(title="a", slug="a")
        assert not any("seo_suite_indexnow" in q["sql"] for q in queries.captured_queries)
        assert len(callbacks) == 1

    def test_delete_listed_queues_url(self, on, commit, django_assert_max_num_queries):
        (article,) = _create(commit, "a")
        PendingUrl.objects.all().delete()
        with django_assert_max_num_queries(10):  # 8, plus the lookup's savepoint and its release
            commit(article.delete)
        row = PendingUrl.objects.get()
        assert row.url == f"https://{HOST}/articles/a/" and row.section == ""

    def test_delete_unlisted_queues_nothing(self, on, commit, monkeypatch):
        _noindex(monkeypatch)
        draft, noidx = _create(commit, "draft-a", "noidx-b")
        PendingUrl.objects.all().delete()
        commit(draft.delete)
        commit(noidx.delete)
        assert PendingUrl.objects.count() == 0

    def test_hidden_section_model_not_watched(self, settings, opener, commit):
        settings.SEO_SUITE = indexnow_settings(
            {
                **settings.SEO_SUITE,
                "SITEMAPS": {"articles": PublishedSitemap},
                "SITEMAP_HIDDEN": {"secret_path": SECRET, "sections": ["articles"]},
            }
        )
        assert connected_models() == {}
        (article,) = _create(commit, "a")
        commit(article.delete)
        assert PendingUrl.objects.count() == 0

    def test_enqueue_on_save_false(self, settings, opener, commit):
        settings.SEO_SUITE = indexnow_settings(
            {**settings.SEO_SUITE, "SITEMAPS": {"articles": PublishedSitemap}}, ENQUEUE_ON_SAVE=False
        )
        _create(commit, "a")
        assert PendingUrl.objects.count() == 0

    def test_guard_every_host_disconnects(self, on, settings, commit):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXING_GUARD": True}
        assert connected_models() == {}
        _create(commit, "a")
        assert PendingUrl.objects.count() == 0

    def test_raw_saves_ignored(self, on, commit):
        article = Article(title="a", slug="a")
        commit(enqueue_module._on_save, Article, article, raw=True)
        assert PendingUrl.objects.count() == 0

    def test_without_ignore_conflicts(self, on, commit, monkeypatch):
        monkeypatch.setattr(connection.features, "supports_ignore_conflicts", False)
        (article,) = _create(commit, "a")
        commit(article.save)
        assert PendingUrl.objects.count() == 1

    def test_insert_failure_never_breaks_the_save(self, on, commit, monkeypatch, caplog):
        def boom(*args, **kwargs):
            raise RuntimeError("database is down")

        from django.db.models.query import QuerySet

        monkeypatch.setattr(QuerySet, "bulk_create", boom)
        (article,) = _create(commit, "a")
        assert Article.objects.filter(pk=article.pk).exists()
        assert "could not queue" in caplog.text

    def test_delete_failure_never_breaks_the_delete(self, on, commit, monkeypatch, caplog):
        (article,) = _create(commit, "a")
        monkeypatch.setattr(enqueue_module, "public_sections", lambda: 1 / 0)
        commit(article.delete)
        assert not Article.objects.filter(pk=article.pk).exists()
        assert "deleted object" in caplog.text

    def test_manual_enqueue(self, on, commit):
        article = Article.objects.create(title="a", slug="a")
        PendingUrl.objects.all().delete()
        commit(enqueue_object, article)
        commit(enqueue_url, f"https://{HOST}/landing/")
        assert PendingUrl.objects.count() == 2

    def test_follows_setting_changes(self, settings, opener):
        settings.SEO_SUITE = indexnow_settings({**settings.SEO_SUITE, "SITEMAPS": {"articles": PublishedSitemap}})
        assert set(connected_models()) == {Article}
        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": {"events": EventSitemap}}
        assert set(connected_models()) == {Event}


# -- send ----------------------------------------------------------------------------------------------------
class TestSend:
    def test_sends_listed_urls_and_deletes_rows(self, on, commit, monkeypatch):
        _noindex(monkeypatch)
        _create(commit, "a", "b", "draft-c", "noidx-d")
        report = send()
        assert report.exit_code == 0 and report.urls_sent == 2
        assert sorted(on.urls) == [f"https://{HOST}/articles/a/", f"https://{HOST}/articles/b/"]
        assert len(on.requests) == 1 and on.requests[0].body["host"] == HOST
        assert PendingUrl.objects.count() == 0

    def test_202_is_received(self, on, commit):
        on.answers = [202]
        _create(commit, "a")
        assert send().urls_sent == 1 and PendingUrl.objects.count() == 0

    @pytest.mark.parametrize("status", [400, 422])
    def test_refused_rows_dropped_and_logged(self, on, commit, caplog, status):
        on.answers = [status]
        _create(commit, "a")
        report = send()
        assert report.urls_rejected == 1 and PendingUrl.objects.count() == 0
        assert f"HTTP {status}" in caplog.text and "articles/a" not in caplog.text

    def test_403_keeps_rows_and_stops(self, on, commit, caplog):
        on.answers = [403]
        _create(commit, "a")
        report = send()
        assert report.outcome is Outcome.KEY_REJECTED and report.exit_code == 1
        row = PendingUrl.objects.get()
        assert row.claim_token is None and row.attempts == 0 and KEY not in caplog.text

    def test_429_with_retry_after(self, on, commit):
        on.answers = [(429, {"Retry-After": "3600"})]
        _create(commit, "a")
        before = timezone.now()
        report = send()
        assert report.outcome is Outcome.BACKED_OFF and report.exit_code == 0
        row = PendingUrl.objects.get()
        assert row.attempts == 1 and row.claim_token is None
        assert datetime.timedelta(minutes=59) < row.next_attempt_at - before < datetime.timedelta(minutes=61)

    def test_429_without_retry_after_waits_ten_minutes(self, on, commit):
        on.answers = [429]
        _create(commit, "a")
        before = timezone.now()
        send()
        wait = PendingUrl.objects.get().next_attempt_at - before
        assert datetime.timedelta(minutes=9) < wait < datetime.timedelta(minutes=11)

    def test_5xx_backoff_grows(self, on, commit):
        on.answers = [500]
        (article,) = _create(commit, "a")
        PendingUrl.objects.update(attempts=3)
        before = timezone.now()
        send()
        row = PendingUrl.objects.get()
        assert row.attempts == 4
        assert datetime.timedelta(minutes=15) < row.next_attempt_at - before < datetime.timedelta(minutes=17)

    def test_backed_off_rows_are_not_due(self, on, commit):
        on.answers = [500]
        _create(commit, "a")
        send()
        assert send().batches == 0 and len(on.requests) == 1

    def test_tenth_failure_drops(self, on, commit, caplog):
        on.answers = [503]
        _create(commit, "a")
        PendingUrl.objects.update(attempts=9)
        report = send()
        assert report.rows_given_up == 1 and PendingUrl.objects.count() == 0
        assert "gave up" in caplog.text

    @pytest.mark.parametrize("error", [TimeoutError("timed out"), ConnectionRefusedError()])
    def test_no_answer_backs_off(self, on, commit, error):
        on.answers = [error]
        _create(commit, "a")
        assert send().outcome is Outcome.BACKED_OFF
        assert PendingUrl.objects.get().attempts == 1

    def test_redirect_not_followed(self, on, commit):
        on.answers = [(301, {"Location": "https://evil.example/indexnow"})]
        _create(commit, "a")
        send()
        assert len(on.requests) == 1 and PendingUrl.objects.get().attempts == 1

    def test_off_host_and_hidden_url_rows_dropped(self, on, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAP_HIDDEN": {"secret_path": SECRET, "sections": []}}
        _row(url="https://other.example/a/")
        _row(url=f"https://{HOST}/{SECRET}/sitemap.xml")
        _row(url=f"https://{HOST}/ok/")
        report = send()
        assert on.urls == [f"https://{HOST}/ok/"] and report.urls_dropped == 2
        assert PendingUrl.objects.count() == 0

    def test_rows_of_a_now_hidden_section_send_nothing(self, on, settings):
        article = Article.objects.create(title="a", slug="a")
        _section_row(article)
        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAP_HIDDEN": {"secret_path": SECRET}}
        send()
        assert on.requests == [] and PendingUrl.objects.count() == 0

    def test_guard_host_mode_sends_nothing(self, on, settings, commit):
        _create(commit, "a")
        _row(url=f"https://{HOST}/b/")
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXING_GUARD": True, "INDEXING_GUARD_HOSTS": [HOST]}
        send()
        assert on.requests == [] and PendingUrl.objects.count() == 0

    def test_groups_by_host(self, on, settings):
        from django.apps import apps

        if not apps.is_installed("django.contrib.sites"):
            pytest.skip("needs django.contrib.sites for a second own host")
        from django.contrib.sites.models import Site

        # Several own hosts come from the Site domains, used when CANONICAL_DOMAIN is not set.
        settings.SEO_SUITE = {**settings.SEO_SUITE, "CANONICAL_DOMAIN": None}
        Site.objects.update_or_create(pk=settings.SITE_ID, defaults={"domain": HOST, "name": HOST})
        Site.objects.create(domain="second.example", name="second")
        _row(url=f"https://{HOST}/a/")
        _row(url="https://second.example/b/")
        send()
        assert sorted(request.body["host"] for request in on.requests) == [HOST, "second.example"]

    def test_batches_of_10000(self, on, monkeypatch):
        monkeypatch.setattr(sending, "MAX_URLS_PER_REQUEST", 2)
        for i in range(5):
            _row(url=f"https://{HOST}/p{i}/")
        send()
        assert [len(r.body["urlList"]) for r in on.requests] == [2, 2, 1]

    def test_dry_run_changes_nothing(self, on, commit):
        _create(commit, "a")
        report = send(dry_run=True)
        assert report.urls_sent == 1 and on.requests == []
        row = PendingUrl.objects.get()
        assert row.claim_token is None and row.attempts == 0

    def test_expired_rows_dropped(self, on):
        _row(url=f"https://{HOST}/old/", queued_at=timezone.now() - datetime.timedelta(days=8))
        report = send()
        assert report.rows_expired == 1 and on.requests == [] and PendingUrl.objects.count() == 0

    @pytest.mark.django_db(transaction=True)
    def test_expired_rows_purged_first(self, on):
        _row(url=f"https://{HOST}/old/", queued_at=timezone.now() - datetime.timedelta(days=8))
        report = send()
        assert report.rows_expired == 1 and report.batches == 0 and on.requests == []

    def test_claimed_rows_not_sent_twice(self, on, commit):
        _create(commit, "a")
        token, rows = sending._claim(timezone.now())
        assert len(rows) == 1
        assert send().batches == 0 and on.requests == []
        PendingUrl.objects.update(claimed_until=timezone.now() - datetime.timedelta(seconds=1))
        assert send().urls_sent == 1

    def test_building_failure_releases_claims(self, on, commit, monkeypatch):
        _create(commit, "a")
        monkeypatch.setattr(sending, "own_hosts", lambda: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            send_batch()
        assert PendingUrl.objects.get().claim_token is None

    def test_max_seconds_leaves_work(self, on, monkeypatch):
        monkeypatch.setattr(sending, "BATCH_ROWS", 1)
        for i in range(3):
            _row(url=f"https://{HOST}/p{i}/")
        ticks = iter(range(0, 1000, 10))
        monkeypatch.setattr(sending.time, "monotonic", lambda: next(ticks))
        report = send(max_seconds=5)
        assert report.exit_code == 2 and report.work_left and PendingUrl.objects.count() == 2

    def test_bounded_queries_per_batch(self, on, monkeypatch):
        for i in range(30):
            Article.objects.create(title=f"a{i}", slug=f"a{i}")
        PendingUrl.objects.all().delete()
        for article in Article.objects.all():
            _section_row(article)
        with CaptureQueriesContext(connection) as queries:
            send_batch()
        few = len(queries)
        for i in range(30, 300):
            Article.objects.create(title=f"a{i}", slug=f"a{i}")
        for article in Article.objects.filter(pk__gt=PendingUrl.objects.count()):
            _row(
                key=dedupe_key("articles", "testapp.article", str(article.pk)),
                section="articles",
                object_label="testapp.article",
                object_pk=str(article.pk),
            )
        with CaptureQueriesContext(connection) as queries:
            send_batch()
        assert len(queries) <= few + 2, [q["sql"] for q in queries.captured_queries]


class TestSendCommand:
    def _run(self, *args):
        from seo_suite.management.commands.seo_indexnow import Command

        out = StringIO()
        command = Command(stdout=out, stderr=out)
        call_command(command, *args)
        return command.exit_code, out.getvalue()

    def test_nothing(self, on):
        assert self._run("send") == (0, "Nothing to send.\n")

    def test_send(self, on, commit):
        _create(commit, "a")
        code, output = self._run("send", "--max-seconds", "30")
        assert code == 0 and "Sent 1 URL" in output

    def test_status(self, on, commit):
        _create(commit, "a")
        code, output = self._run("status")
        assert code == 0 and "1 row(s)" in output and KEY not in output


# -- concurrency (a real database with several connections) ----------------------------------------------
def _in_memory_sqlite() -> bool:
    return connection.vendor == "sqlite" and connection.is_in_memory_db()


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif("_in_memory_sqlite()", reason="needs a database several threads can share")
def test_two_concurrent_runs_send_nothing_twice(settings, monkeypatch):
    settings.SEO_SUITE = indexnow_settings({**settings.SEO_SUITE, "SITEMAPS": {"articles": PublishedSitemap}})
    for i in range(200):
        _row(url=f"https://{HOST}/p{i}/")
    monkeypatch.setattr(sending, "BATCH_ROWS", 20)
    sent, lock = [], threading.Lock()

    class SlowOpener(FakeOpener):
        def open(self, request, timeout=None):
            response = super().open(request, timeout)
            with lock:
                sent.extend(self.requests[-1].body["urlList"])
            time.sleep(0.01)
            return response

    monkeypatch.setattr(client_module, "OPENER", SlowOpener())
    from django.db import connections

    def run():
        try:
            send(max_seconds=30)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(sent) == len(set(sent)) == 200
    assert PendingUrl.objects.count() == 0


# -- purge, admin --------------------------------------------------------------------------------------
class TestPurge:
    def test_target_registered(self, settings):
        target = purge_registry.get("indexnow")
        assert target.model is PendingUrl and target.age_field == "queued_at"
        assert target.retention_days() == 7
        settings.SEO_SUITE = indexnow_settings(settings.SEO_SUITE, MAX_AGE_DAYS=3)
        assert target.retention_days() == 3

    @pytest.mark.django_db(transaction=True)
    def test_seo_purge(self):
        _row(url=f"https://{HOST}/a/", queued_at=timezone.now() - datetime.timedelta(days=30))
        _row(url=f"https://{HOST}/b/")
        call_command("seo_purge", "indexnow", "--older-than", "7", stdout=StringIO(), stderr=StringIO())
        assert list(PendingUrl.objects.values_list("url", flat=True)) == [f"https://{HOST}/b/"]


class TestAdmin:
    def test_changelist_and_send_action(self, on, admin_client, commit):
        _create(commit, "a")
        assert admin_client.get("/admin/seo_suite_indexnow/pendingurl/").status_code == 200
        row = PendingUrl.objects.get()
        response = admin_client.post(
            "/admin/seo_suite_indexnow/pendingurl/",
            {"action": "send_one_batch", "_selected_action": [row.pk]},
            follow=True,
        )
        assert response.status_code == 200
        assert len(on.requests) == 1 and PendingUrl.objects.count() == 0
        assert on.requests[0].timeout <= 10

    def test_rows_are_read_only(self, on, admin_client):
        row = _row(url=f"https://{HOST}/a/")
        assert admin_client.get("/admin/seo_suite_indexnow/pendingurl/add/").status_code == 403
        response = admin_client.post(f"/admin/seo_suite_indexnow/pendingurl/{row.pk}/change/", {"url": "x"})
        assert response.status_code == 403
        assert PendingUrl.objects.get().url == f"https://{HOST}/a/"

    def test_not_configured_message(self, settings, admin_client, opener):
        row = _row(url=f"https://{HOST}/a/")
        response = admin_client.post(
            "/admin/seo_suite_indexnow/pendingurl/",
            {"action": "send_one_batch", "_selected_action": [row.pk]},
            follow=True,
        )
        assert "not configured" in response.content.decode() and opener.requests == []

    def test_refused_under_atomic_requests(self, on, admin_client, commit, monkeypatch):
        _create(commit, "a")
        monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
        row = PendingUrl.objects.get()
        response = admin_client.post(
            "/admin/seo_suite_indexnow/pendingurl/",
            {"action": "send_one_batch", "_selected_action": [row.pk]},
            follow=True,
        )
        assert "ATOMIC_REQUESTS" in response.content.decode() and on.requests == []


# -- review fixes ----------------------------------------------------------------------------------------
class TestHardening:
    def test_broken_section_backs_off_and_the_queue_moves_on(self, on, commit, monkeypatch, caplog):
        (article,) = _create(commit, "a")
        _row(url=f"https://{HOST}/fixed/")

        def boom(*args, **kwargs):
            raise RuntimeError("lookup failed")

        monkeypatch.setattr(sending, "items_by_pk", boom)
        report = send()
        assert on.urls == [f"https://{HOST}/fixed/"]
        row = PendingUrl.objects.get()
        assert row.section == "articles" and row.attempts == 1 and row.claim_token is None
        assert row.next_attempt_at > timezone.now() and report.retry_at is not None
        assert "section 'articles'" in caplog.text

    def test_batch_failure_counts_an_attempt(self, on, commit, monkeypatch):
        _create(commit, "a")
        monkeypatch.setattr(sending, "own_hosts", lambda: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            send_batch()
        row = PendingUrl.objects.get()
        assert row.claim_token is None and row.attempts == 1

    def test_claim_running_out_stops_before_posting(self, on, commit, monkeypatch):
        _create(commit, "a")
        monkeypatch.setattr(sending, "CLAIM_SECONDS", 0)
        report = send()
        assert report.outcome is Outcome.OUT_OF_TIME and report.exit_code == 2 and on.requests == []
        row = PendingUrl.objects.get()
        assert row.claim_token is None and row.attempts == 0

    def test_refused_inside_a_transaction(self, on):
        from django.db import transaction

        with transaction.atomic(), pytest.raises(RuntimeError):
            send_batch()

    def test_row_limit(self, on):
        for i in range(3):
            _row(url=f"https://{HOST}/p{i}/")
        report = send_batch(rows=2)
        assert report.urls_sent == 2 and PendingUrl.objects.count() == 1

    def test_save_without_lastmod_field_queues_nothing(self, on, commit):
        (article,) = _create(commit, "a")
        PendingUrl.objects.all().delete()
        commit(article.save, update_fields=["title"])
        assert PendingUrl.objects.count() == 0
        article.updated_at = timezone.now()
        commit(article.save, update_fields=["updated_at"])
        assert PendingUrl.objects.count() == 1

    def test_one_row_per_site(self, on, commit, monkeypatch):
        (article,) = _create(commit, "a")
        PendingUrl.objects.all().delete()
        for site_id in (1, 2, 2):
            monkeypatch.setattr(enqueue_module, "_site_id", lambda site_id=site_id: site_id)
            commit(article.save)
        assert sorted(PendingUrl.objects.values_list("site_id", flat=True)) == [1, 2]

    def test_failing_lookup_query_does_not_break_the_delete(self, on, commit, monkeypatch, caplog):
        """A real failing query in the lookup (on PostgreSQL it would abort the delete without a savepoint)."""
        (article,) = _create(commit, "a")

        def failing_query(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM seo_suite_no_such_table")

        monkeypatch.setattr(enqueue_module, "items_by_pk", failing_query)
        commit(article.delete)
        assert not Article.objects.filter(pk=article.pk).exists()
        assert "deleted object" in caplog.text

    def test_delete_lookups_capped_per_transaction(self, on, commit, monkeypatch, caplog):
        _create(commit, "a", "b", "c")
        PendingUrl.objects.all().delete()
        monkeypatch.setattr(enqueue_module, "MAX_DELETES_PER_TRANSACTION", 2)
        commit(Article.objects.all().delete)
        assert PendingUrl.objects.count() == 2 and "at most 2 deletes" in caplog.text

    def test_expired_rows_counted_once(self, on):
        _row(url=f"https://{HOST}/old/", queued_at=timezone.now() - datetime.timedelta(days=8))
        report = send()
        assert report.rows_expired == 1 and report.rows_done == 0

    def test_send_command_when_every_failure_was_given_up(self, on):
        from seo_suite.management.commands.seo_indexnow import Command

        on.answers = [500]
        _row(url=f"https://{HOST}/a/", attempts=sending.MAX_ATTEMPTS - 1)
        out = StringIO()
        command = Command(stdout=out, stderr=out)
        call_command(command, "send")
        assert command.exit_code == 0 and "dropped" in out.getvalue() and PendingUrl.objects.count() == 0
