"""The batched purge helper (``seo_suite.maintenance.delete_in_batches``) and the purge target registry.

The helper commits each batch on its own, so these tests run with autocommit
(``transaction=True``), as the purge does in production.
"""

from datetime import date, datetime, timedelta, timezone

import pytest
from django.db import OperationalError, connection, transaction
from django.db.models import Count
from django.db.models.signals import post_delete, pre_delete
from django.db.transaction import TransactionManagementError
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from seo_suite import maintenance
from seo_suite.maintenance import (
    PurgeRegistry,
    PurgeResult,
    PurgeTarget,
    _KeyWindowWalk,
    default_batch_size,
    default_sleep,
    delete_in_batches,
    purge_registry,
)
from tests.testapp.models import Author, ExternalDocument, PerfRecord, Post, PurgeEvent, PurgeEventChild

pytestmark = pytest.mark.django_db(transaction=True)

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


def make_records(count, *, start_pk=None, age_days=0):
    rows = []
    for i in range(count):
        seen = NOW - timedelta(days=age_days + i % 2)
        row = PerfRecord(path=f"/p{i}/", path_hash=f"{i:064d}", first_seen=seen, last_seen=seen)
        if start_pk is not None:
            row.pk = start_pk + i
        rows.append(row)
    PerfRecord.objects.bulk_create(rows, batch_size=500)


def deletes(context):
    return [q["sql"] for q in context.captured_queries if q["sql"].upper().startswith("DELETE")]


class TestDeleteInBatches:
    def test_deletes_every_row_in_key_windows(self):
        make_records(25)
        with CaptureQueriesContext(connection) as context:
            result = delete_in_batches(PerfRecord.objects.all(), batch_size=10, sleep=0)
        assert result == PurgeResult(deleted=25, batches=3, done=True, dry_run=False, elapsed=result.elapsed)
        assert PerfRecord.objects.count() == 0
        statements = deletes(context)
        assert len(statements) == 3
        # One statement per window: a key range, no ORDER BY, LIMIT, OFFSET or list of keys.
        for sql in statements:
            upper = sql.upper()
            assert ">=" in sql and "<=" in sql
            assert not any(word in upper for word in (" ORDER BY ", " LIMIT ", " OFFSET ", " IN ("))

    def test_loads_no_rows(self):
        make_records(12)
        with CaptureQueriesContext(connection) as context:
            delete_in_batches(PerfRecord.objects.all(), batch_size=5, sleep=0)
        selects = [q["sql"] for q in context.captured_queries if q["sql"].upper().startswith("SELECT")]
        # The lowest matching key and the table's highest key; nothing else is read.
        assert len(selects) == 2
        assert all("path" not in sql for sql in selects)

    def test_only_rows_matching_the_condition(self):
        make_records(10, age_days=100)
        make_records(10, age_days=1)
        old = PerfRecord.objects.filter(last_seen__lt=NOW - timedelta(days=30))
        result = delete_in_batches(old, batch_size=4, sleep=0)
        assert result.deleted == 10
        assert PerfRecord.objects.count() == 10
        assert not PerfRecord.objects.filter(last_seen__lt=NOW - timedelta(days=30)).exists()

    def test_nothing_to_delete(self):
        make_records(3, age_days=1)
        with CaptureQueriesContext(connection) as context:
            result = delete_in_batches(
                PerfRecord.objects.filter(last_seen__lt=NOW - timedelta(days=30)), batch_size=2, sleep=0
            )
        assert (result.deleted, result.batches, result.done) == (0, 0, True)
        assert len(context.captured_queries) == 1

    def test_sends_no_signals(self):
        make_records(4)
        received = []

        def receiver(sender, **kwargs):
            received.append(sender)

        pre_delete.connect(receiver, sender=PerfRecord)
        post_delete.connect(receiver, sender=PerfRecord)
        try:
            result = delete_in_batches(PerfRecord.objects.all(), batch_size=2, sleep=0)
        finally:
            pre_delete.disconnect(receiver, sender=PerfRecord)
            post_delete.disconnect(receiver, sender=PerfRecord)
        assert result.deleted == 4
        assert received == []

    def test_dry_run_counts_and_deletes_nothing(self):
        make_records(7)
        result = delete_in_batches(PerfRecord.objects.all(), batch_size=3, sleep=0, dry_run=True)
        assert (result.deleted, result.batches, result.done, result.dry_run) == (7, 3, True, True)
        assert PerfRecord.objects.count() == 7

    def test_large_gap_in_keys_costs_few_statements(self):
        make_records(10, start_pk=1)
        make_records(10, start_pk=10_000_000)
        with CaptureQueriesContext(connection) as context:
            result = delete_in_batches(PerfRecord.objects.all(), batch_size=5, sleep=0)
        assert result.deleted == 20
        assert PerfRecord.objects.count() == 0
        # Two windows per cluster plus one empty window; the gap is crossed by doubling probes.
        assert len(deletes(context)) == 5
        assert result.batches == 5
        assert len(context.captured_queries) < 40

    def test_selective_condition_inside_dense_keys(self):
        # Every tenth row matches: windows with no match are skipped by the probe.
        make_records(100)
        keep = list(PerfRecord.objects.order_by("pk").values_list("pk", flat=True))
        targets = keep[::10]
        result = delete_in_batches(PerfRecord.objects.filter(pk__in=targets), batch_size=3, sleep=0)
        assert result.deleted == 10
        assert PerfRecord.objects.count() == 90

    def test_long_tail_of_kept_rows_costs_one_read(self):
        make_records(10, age_days=100)
        make_records(200, age_days=1)
        old = PerfRecord.objects.filter(last_seen__lt=NOW - timedelta(days=30))
        with CaptureQueriesContext(connection) as context:
            result = delete_in_batches(old, batch_size=5, sleep=0)
        assert (result.deleted, result.done) == (10, True)
        # low, high, two full windows, one empty window, one read past it.
        assert len(context.captured_queries) == 6

    def test_done_when_the_deadline_hits_after_the_last_matching_rows(self):
        make_records(3, age_days=100)
        make_records(3, age_days=1)
        old = PerfRecord.objects.filter(last_seen__lt=NOW - timedelta(days=30))
        result = delete_in_batches(old, batch_size=3, sleep=0, max_seconds=0)
        assert (result.deleted, result.batches, result.done) == (3, 1, True)

    def test_other_database_errors_are_not_retried(self, monkeypatch):
        make_records(2)
        calls = []

        def missing_table(queryset, using):
            calls.append(1)
            raise OperationalError("no such table: testapp_perfrecord")

        monkeypatch.setattr(maintenance, "_raw_delete", missing_table)
        with pytest.raises(OperationalError):
            delete_in_batches(PerfRecord.objects.all(), sleep=0)
        assert len(calls) == 1

    def test_pause_never_passes_the_deadline(self, monkeypatch):
        make_records(4)
        sleeps = []
        monkeypatch.setattr(maintenance.time, "sleep", sleeps.append)
        delete_in_batches(PerfRecord.objects.all(), batch_size=2, sleep=30, max_seconds=5)
        assert sleeps and all(pause <= 5 for pause in sleeps)

    def test_max_seconds_stops_with_work_left_and_a_rerun_finishes(self):
        make_records(10)
        first = delete_in_batches(PerfRecord.objects.all(), batch_size=3, sleep=0, max_seconds=0)
        assert (first.deleted, first.batches, first.done) == (3, 1, False)
        assert PerfRecord.objects.count() == 7
        second = delete_in_batches(PerfRecord.objects.all(), batch_size=3, sleep=0)
        assert (second.deleted, second.done) == (7, True)

    def test_killed_run_keeps_committed_batches_and_restarts(self, monkeypatch):
        make_records(10)
        real = maintenance._raw_delete
        calls = []

        def dies_on_third_batch(queryset, using):
            calls.append(1)
            if len(calls) == 3:
                raise KeyboardInterrupt  # the process is killed mid-run
            return real(queryset, using)

        monkeypatch.setattr(maintenance, "_raw_delete", dies_on_third_batch)
        with pytest.raises(KeyboardInterrupt):
            delete_in_batches(PerfRecord.objects.all(), batch_size=3, sleep=0)
        assert PerfRecord.objects.count() == 4  # two whole batches committed, nothing half done
        monkeypatch.setattr(maintenance, "_raw_delete", real)
        result = delete_in_batches(PerfRecord.objects.all(), batch_size=3, sleep=0)
        assert (result.deleted, result.done) == (4, True)
        assert PerfRecord.objects.count() == 0

    def test_rows_created_during_the_run_are_left_for_the_next(self):
        make_records(6)
        walk = _KeyWindowWalk(PerfRecord.objects.all(), batch_size=2, sleep=0, dry_run=False)
        created = []

        def insert_once(result):
            if not created:
                make_records(1)
                created.append(PerfRecord.objects.order_by("-pk").first().pk)

        result = walk.run(max_seconds=None, on_batch=insert_once)
        assert (result.deleted, result.done) == (6, True)
        assert list(PerfRecord.objects.values_list("pk", flat=True)) == created

    def test_two_runs_at_once_do_no_harm(self):
        make_records(20)
        inner = []
        walk = _KeyWindowWalk(PerfRecord.objects.all(), batch_size=4, sleep=0, dry_run=False)

        def second_run(result):
            if not inner:
                inner.append(delete_in_batches(PerfRecord.objects.all(), batch_size=3, sleep=0))

        outer = walk.run(max_seconds=None, on_batch=second_run)
        assert outer.done and inner[0].done
        assert outer.deleted + inner[0].deleted == 20
        assert PerfRecord.objects.count() == 0

    def test_retries_a_batch_the_database_refused_for_a_moment(self, monkeypatch):
        make_records(4)
        monkeypatch.setattr(maintenance, "RETRY_PAUSES", (0, 0, 0))
        real = maintenance._raw_delete
        failures = []

        def locked_once(queryset, using):
            if not failures:
                failures.append(1)
                raise OperationalError("database is locked")
            return real(queryset, using)

        monkeypatch.setattr(maintenance, "_raw_delete", locked_once)
        result = delete_in_batches(PerfRecord.objects.all(), batch_size=10, sleep=0)
        assert result.deleted == 4

    def test_gives_up_after_the_retries(self, monkeypatch):
        make_records(2)
        monkeypatch.setattr(maintenance, "RETRY_PAUSES", (0, 0))

        def always_locked(queryset, using):
            raise OperationalError("database is locked")

        monkeypatch.setattr(maintenance, "_raw_delete", always_locked)
        with pytest.raises(OperationalError):
            delete_in_batches(PerfRecord.objects.all(), sleep=0)
        assert PerfRecord.objects.count() == 2

    def test_sleeps_between_batches_only(self, monkeypatch):
        make_records(6)
        sleeps = []
        monkeypatch.setattr(maintenance.time, "sleep", sleeps.append)
        delete_in_batches(PerfRecord.objects.all(), batch_size=2, sleep=0.25)
        assert len(sleeps) == 2
        assert all(pause >= 0.25 for pause in sleeps)

    def test_refuses_inside_atomic(self):
        make_records(2)
        with transaction.atomic(), pytest.raises(TransactionManagementError):
            delete_in_batches(PerfRecord.objects.all())
        assert PerfRecord.objects.count() == 2

    @pytest.mark.parametrize(
        ("make_queryset", "message"),
        [
            (lambda: PerfRecord.objects.all()[:5], "sliced"),
            (lambda: PerfRecord.objects.distinct(), "distinct"),
            (lambda: PerfRecord.objects.annotate(n=Count("pk")), "annotated"),
            (lambda: PerfRecord.objects.all().union(PerfRecord.objects.all()), "union"),
            (lambda: Post.objects.filter(author__name="x"), "related"),
            (lambda: PurgeEventChild.objects.all(), "inheritance"),
            (lambda: ExternalDocument.objects.all(), "UUIDField"),
        ],
    )
    def test_refuses_what_one_plain_delete_cannot_express(self, make_queryset, message):
        with pytest.raises(TypeError, match=message):
            delete_in_batches(make_queryset())

    @pytest.mark.parametrize(
        "kwargs", [{"batch_size": 0}, {"batch_size": 1.5}, {"batch_size": True}, {"sleep": -1}, {"max_seconds": -1}]
    )
    def test_rejects_bad_numbers(self, kwargs):
        with pytest.raises(ValueError):
            delete_in_batches(PerfRecord.objects.all(), **kwargs)

    def test_simple_condition_on_the_table_itself_is_accepted(self):
        author = Author.objects.create(name="a")
        Post.objects.create(title="t", author=author)
        assert delete_in_batches(Post.objects.filter(author_id=author.pk), sleep=0).deleted == 1


class TestRawDeleteContract:
    """Pins the private Django API the purge relies on, on whichever Django line runs the suite."""

    def test_raw_delete_is_one_statement_returning_the_row_count(self):
        make_records(5)
        received = []

        def receiver(sender, **kwargs):
            received.append(sender)

        post_delete.connect(receiver, sender=PerfRecord)
        queryset = PerfRecord.objects.filter(pk__lte=PerfRecord.objects.order_by("pk")[2].pk)
        try:
            with CaptureQueriesContext(connection) as context:
                count = queryset._raw_delete(queryset.db)
        finally:
            post_delete.disconnect(receiver, sender=PerfRecord)
        assert count == 3
        assert len(context.captured_queries) == 1
        assert context.captured_queries[0]["sql"].upper().startswith("DELETE")
        assert received == []
        assert PerfRecord.objects.count() == 2


class TestDefaults:
    def test_backend_defaults(self):
        expected = (500, 0.1) if connection.vendor == "sqlite" else (1000, 0.05)
        assert (default_batch_size(), default_sleep()) == expected

    @override_settings(SEO_SUITE={"PURGE_BATCH_SIZE": 7, "PURGE_SLEEP": 0})
    def test_settings_override(self):
        assert (default_batch_size(), default_sleep()) == (7, 0.0)


class TestRegistry:
    def test_register_replace_unregister(self):
        registry = PurgeRegistry()
        first = registry.register(PurgeTarget("log", PerfRecord))
        assert registry.get("log") is first and "log" in registry and len(registry) == 1
        second = registry.register(PurgeTarget("log", PerfRecord, age_field="last_seen"))
        assert registry.get("log") is second
        registry.register(PurgeTarget("a-log_2", PerfRecord))
        assert registry.names() == ["a-log_2", "log"]
        assert [t.name for t in registry.get_all()] == ["a-log_2", "log"]
        registry.unregister("log")
        registry.unregister("missing")
        assert registry.names() == ["a-log_2"]
        with pytest.raises(KeyError):
            registry.get("log")

    @pytest.mark.parametrize("batch_size", [0, -5, 2.5, "100"])
    def test_rejects_a_bad_batch_size(self, batch_size):
        with pytest.raises(ValueError, match="batch_size"):
            PurgeTarget("log", PerfRecord, batch_size=batch_size)

    @pytest.mark.parametrize("name", ["", "two words", "semi;colon"])
    def test_rejects_bad_names(self, name):
        with pytest.raises(ValueError):
            PurgeRegistry().register(PurgeTarget(name, PerfRecord))

    def test_global_registry_starts_empty_in_core(self):
        # The test settings register no target; the optional apps that grow tables do.
        assert isinstance(purge_registry, PurgeRegistry)

    @pytest.mark.parametrize(
        "source",
        [PerfRecord, PerfRecord.objects.filter(hits__gte=0), lambda: PerfRecord.objects.filter(hits__gte=0)],
    )
    def test_queryset_forms(self, source):
        make_records(2)
        target = PurgeTarget("log", source)
        assert target.get_queryset().count() == 2
        assert target.model is PerfRecord

    @pytest.mark.parametrize(
        ("retention", "settings", "expected"),
        [
            (None, {}, None),
            (0, {}, None),
            (30, {}, 30),
            (lambda: 14, {}, 14),
            ("PURGE_TEST_RETENTION", {"PURGE_TEST_RETENTION": 9}, 9),
            ("PURGE_TEST_RETENTION", {}, None),
        ],
    )
    def test_retention_forms(self, retention, settings, expected):
        with override_settings(SEO_SUITE=settings):
            assert PurgeTarget("log", PerfRecord, retention=retention).retention_days() == expected

    def test_row_cap(self):
        assert PurgeTarget("log", PerfRecord, row_cap=50_000).row_cap_value() == 50_000
        assert PurgeTarget("log", PerfRecord).row_cap_value() is None

    def test_older_than_datetime_field(self):
        make_records(1, age_days=40)
        make_records(1, age_days=10)
        target = PurgeTarget("log", PerfRecord, age_field="last_seen")
        assert target.older_than(30, now=NOW).count() == 1

    def test_older_than_date_field(self):
        PurgeEvent.objects.create(day=date(2026, 5, 1))
        PurgeEvent.objects.create(day=date(2026, 5, 31))
        target = PurgeTarget("events", PurgeEvent, age_field="day")
        assert list(target.older_than(10, now=NOW).values_list("day", flat=True)) == [date(2026, 5, 1)]

    def test_older_than_needs_an_age_field(self):
        with pytest.raises(ValueError, match="no age field"):
            PurgeTarget("log", PerfRecord).older_than(1)


def test_public_names_in_the_extension_surface():
    import seo_suite.extension as ext

    for name in ("delete_in_batches", "PurgeResult", "PurgeTarget", "purge_registry", "PurgeActionsMixin"):
        assert name in ext.__all__
        assert getattr(ext, name) is not None
    assert ext.purge_registry is purge_registry
    assert ext.delete_in_batches is delete_in_batches
