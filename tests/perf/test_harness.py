"""Self-tests of the performance harness, run on the standard purge data set.

They prove that the helpers measure what they claim on each database: seeded
data is repeatable, a hashed-path lookup is one indexed query, streaming does
not grow memory with the row count, and the responsiveness probe sees a held
lock and stays responsive during a batched delete.
"""

import random
import time

import pytest
from django.db import transaction
from django.db.models import F, Max, Min
from django.test.utils import CaptureQueriesContext

from tests.perf.data import bulk_seed, data_size, path_hash, perf_record_row
from tests.perf.harness import ResponsivenessProbe, count_queries, peak_memory, time_rounds
from tests.testapp.models import PerfRecord, ProbeTick

pytestmark = pytest.mark.perf

PURGE_BATCH = 1_000


@pytest.fixture
def records(perf_db, perf_dataset):
    return perf_dataset(PerfRecord, "purge", perf_record_row)


def _probe_budget(connection) -> float:
    # Baseline budgets on the shared hosting page: 2 s for SQLite without WAL,
    # 1 s everywhere else.
    if connection.vendor != "sqlite":
        return 1.0
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA journal_mode")
        return 1.0 if cursor.fetchone()[0] == "wal" else 2.0


def test_seeded_rows_are_repeatable(records):
    first = PerfRecord.objects.order_by("pk").values_list("path", "hits", "last_seen")[:20]
    rng = random.Random(0)
    expected = [perf_record_row(i, rng) for i in range(20)]
    assert list(first) == [(row.path, row.hits, row.last_seen) for row in expected]
    assert PerfRecord.objects.count() == records


def test_hashed_path_lookup_is_one_query(records, perf_report):
    wanted = PerfRecord.objects.order_by("-pk").values_list("path", flat=True).first()

    def lookup():
        return PerfRecord.objects.filter(path_hash=path_hash(wanted)).first()

    found, queries = count_queries(lookup)
    timing = time_rounds(lookup, rounds=20)

    assert found.path == wanted
    assert queries == 1
    perf_report.add("hashed path lookup, median", f"{timing.median * 1000:.2f} ms", "< 50 ms")
    assert timing.median < 0.05


def _walk_key_windows(limit):
    """Read up to ``limit`` rows in primary-key order, one batch of PURGE_BATCH per query."""
    seen, last = 0, 0
    while seen < limit:
        rows = PerfRecord.objects.filter(pk__gt=last).order_by("pk").values_list("pk", "path")
        batch = list(rows[: min(PURGE_BATCH, limit - seen)])
        if not batch:
            break
        seen += len(batch)
        last = batch[-1][0]
    return seen


def _iterate(limit):
    return sum(1 for _ in PerfRecord.objects.order_by("pk")[:limit].iterator(chunk_size=PURGE_BATCH))


def test_streaming_memory_does_not_grow_with_rows(records, perf_report):
    """Key-window batches keep memory flat on every database.

    ``iterator()`` is measured and reported but not asserted: on MySQL and
    MariaDB the driver fetches the whole result into Python objects before the
    first row is returned, so its peak grows with the row count there.
    """
    part = max(records // 10, PURGE_BATCH)
    counted_part, part_peak = peak_memory(lambda: _walk_key_windows(part))
    counted_all, all_peak = peak_memory(lambda: _walk_key_windows(records))
    _, iter_part_peak = peak_memory(lambda: _iterate(part))
    _, iter_all_peak = peak_memory(lambda: _iterate(records))

    assert (counted_part, counted_all) == (min(part, records), records)
    perf_report.add(
        "key-window batches, peak memory 10% vs all rows",
        f"{part_peak / 1e6:.1f} MB vs {all_peak / 1e6:.1f} MB",
        "all < 2x part + 1 MB",
    )
    perf_report.add(
        "iterator(), peak memory 10% vs all rows",
        f"{iter_part_peak / 1e6:.1f} MB vs {iter_all_peak / 1e6:.1f} MB",
        "reported only",
    )
    assert all_peak < 2 * part_peak + 1_000_000


def test_probe_sees_a_held_row_lock(perf_db, perf_report):
    """Calibration: a transaction that holds the probe row for 0.5 s must show as a wait."""
    hold = 0.5
    with ResponsivenessProbe() as probe:
        time.sleep(0.1)
        with transaction.atomic():
            ProbeTick.objects.filter(pk=probe._pk).update(ticks=F("ticks") + 1)
            time.sleep(hold)
        time.sleep(0.1)

    perf_report.add("probe, worst write wait under a held lock", f"{probe.result.worst_write:.3f} s", ">= 0.3 s")
    assert probe.result.samples >= 3
    assert probe.result.worst_write >= 0.3, probe.result


def test_probe_during_batched_delete(perf_db, records, perf_dataset, perf_report):
    """The site keeps answering while every row is deleted in primary-key windows of 1,000."""
    bounds = PerfRecord.objects.aggregate(low=Min("pk"), high=Max("pk"))
    batch_times = []
    with ResponsivenessProbe() as probe:
        start = bounds["low"]
        while start <= bounds["high"]:
            began = time.perf_counter()
            queryset = PerfRecord.objects.filter(pk__gte=start, pk__lt=start + PURGE_BATCH)
            queryset._raw_delete(queryset.db)
            batch_times.append(time.perf_counter() - began)
            start += PURGE_BATCH
    perf_dataset.invalidate(PerfRecord)

    budget = _probe_budget(perf_db)
    perf_report.add(f"probe worst wait, delete of {records:,} rows", f"{probe.result.worst:.3f} s", f"< {budget:g} s")
    perf_report.add("one delete batch of 1,000 keys, worst", f"{max(batch_times):.3f} s", "< 0.5 s")
    assert PerfRecord.objects.count() == 0
    assert probe.result.errors == []
    assert probe.result.worst < budget
    assert max(batch_times) < 0.5


def test_bulk_seed_writes_in_batches(perf_db, perf_dataset):
    PerfRecord.objects.all()._raw_delete("default")
    perf_dataset.invalidate(PerfRecord)
    with CaptureQueriesContext(perf_db) as context:
        bulk_seed(PerfRecord, 1_200, perf_record_row, seed=1)
    inserts = [q for q in context.captured_queries if q["sql"].upper().startswith("INSERT")]
    assert PerfRecord.objects.count() == 1_200
    # 500 + 500 + 200; SQLite may split further to stay under its parameter limit.
    assert len(inserts) >= 3
    PerfRecord.objects.all()._raw_delete("default")


@pytest.mark.parametrize(("value", "rows"), [("", 100_000), ("small", 100_000), ("large", 1_000_000), ("250", 250)])
def test_data_size_follows_the_environment(monkeypatch, value, rows):
    monkeypatch.setenv("SEO_SUITE_PERF_SIZE", value)
    assert data_size("purge") == rows


def test_time_rounds_median_and_worst():
    delays = iter([0.0, 0.01, 0.03, 0.02])
    timing = time_rounds(lambda: time.sleep(next(delays)), rounds=3, warmup=1)
    assert len(timing.rounds) == 3
    assert timing.worst >= 0.03
    assert 0.01 <= timing.median < timing.worst
