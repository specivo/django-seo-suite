"""Performance of the batched purge on the standard purge data set (100,000 or 1,000,000 rows).

The budgets are the baseline of the shared hosting design: while the purge
runs, the responsiveness probe's worst wait stays under 1 s (2 s on SQLite
without WAL) with no "database is locked" error, one batch takes under 0.5 s,
and the purge's memory does not grow with the number of rows.

On SQLite the batch budget is a percentile: at most 0.5 % of batches may take
0.5 s or more, and none 2 s or more. SQLite serialises every writer through one
file lock, so a batch occasionally waits behind the probes in the busy handler;
the site-visible waits above still hold. The other databases keep the strict
per-batch budget.

The purge runs with the package defaults (1,000 keys and 0.05 s between
batches, 500 keys and 0.1 s on SQLite), as ``seo_purge`` does.

Two probes run during each purge, each with its own connection: the harness
probe (one read and one write of another table every 50 ms) and a log writer
on the purged table itself, which every 50 ms adds a row, as a 404 log does,
and counts a hit on a random existing row. On MySQL and MariaDB only the log
writer can meet the purge's row locks.
"""

import io
import logging
import random
import threading
import time
from datetime import timedelta

import pytest
from django.core.management import call_command
from django.db import DatabaseError, connections
from django.db.models import F, Max, Min

from seo_suite import maintenance
from seo_suite.maintenance import PurgeTarget, delete_in_batches, purge_registry
from tests.perf.data import EPOCH, perf_record_row
from tests.perf.harness import PROBE_INTERVAL, ProbeResult, ResponsivenessProbe, peak_memory
from tests.perf.test_harness import _probe_budget
from tests.testapp.models import PerfRecord

pytestmark = pytest.mark.perf

# SQLite: share of batches allowed at 0.5 s or more, and the hard ceiling.
SQLITE_SLOW_BATCH_SHARE = 0.005
SQLITE_BATCH_CEILING = 2.0


@pytest.fixture
def records(perf_db, perf_dataset):
    # A purge changes the row count, so the next test rebuilds the data set.
    return perf_dataset(PerfRecord, "purge", perf_record_row)


@pytest.fixture
def batch_times(monkeypatch):
    """Wall time of every DELETE statement the purge sends."""
    times = []
    real = maintenance._raw_delete

    def timed(queryset, using):
        began = time.perf_counter()
        try:
            return real(queryset, using)
        finally:
            times.append(time.perf_counter() - began)

    monkeypatch.setattr(maintenance, "_raw_delete", timed)
    return times


class LogWriter:
    """Write to the purged table every 50 ms while the purge runs, like a 404 log does.

    Each round inserts a new row (a key above the purge's highest) and adds a
    hit to a random existing row, and records how long each took.
    """

    def __init__(self, interval: float = PROBE_INTERVAL):
        self.interval = interval
        self.result = ProbeResult()
        self.inserted: list[int] = []
        self._stop = threading.Event()
        self._rng = random.Random(1)

    def __enter__(self):
        bounds = PerfRecord.objects.aggregate(low=Min("pk"), high=Max("pk"))
        self._low, self._high = bounds["low"] or 1, bounds["high"] or 1
        self._thread = threading.Thread(target=self._run, name="log-writer", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stop.set()
        self._thread.join()

    def _run(self):
        try:
            while not self._stop.wait(self.interval):
                self.result.write_waits.append(self._timed(self._insert))
                self.result.read_waits.append(self._timed(self._hit))
        finally:
            connections["default"].close()

    def _insert(self):
        row = perf_record_row(10_000_000 + len(self.inserted), self._rng)
        row.last_seen = row.first_seen = EPOCH
        row.save()
        self.inserted.append(row.pk)

    def _hit(self):
        pk = self._rng.randint(self._low, self._high)
        PerfRecord.objects.filter(pk=pk).update(hits=F("hits") + 1)

    def _timed(self, operation):
        start = time.perf_counter()
        try:
            operation()
        except DatabaseError as exc:
            self.result.errors.append(f"{type(exc).__name__}: {exc}")
        return time.perf_counter() - start


def _record(perf_report, label, records, probes, batch_times, elapsed, budget):
    probe, writer = probes
    perf_report.add(f"{label}: probe worst wait (other table)", f"{probe.result.worst:.3f} s", f"< {budget:g} s")
    perf_report.add(
        f"{label}: log writer worst insert / hit (same table)",
        f"{writer.result.worst_write:.3f} s / {writer.result.worst_read:.3f} s",
        f"< {budget:g} s",
    )
    errors = len(probe.result.errors) + len(writer.result.errors)
    perf_report.add(f"{label}: probe and writer errors, samples", f"{errors}, {probe.result.samples:,}", "0")
    ordered = sorted(batch_times)
    p99 = ordered[int(len(ordered) * 0.99) - 1] if len(ordered) >= 100 else ordered[-1]
    over = sum(1 for t in ordered if t >= 0.5)
    perf_report.add(
        f"{label}: one batch, median / p99 / worst",
        f"{ordered[len(ordered) // 2]:.3f} / {p99:.3f} / {ordered[-1]:.3f} s, {over} at 0.5 s or more",
        "< 0.5 s",
    )
    duty = sum(batch_times) / elapsed if elapsed else 0
    total = f"{elapsed:.1f} s for {records:,} rows, {len(batch_times):,} batches, busy {duty:.0%}"
    perf_report.add(f"{label}: total", total, "reported")


def _assert_budgets(probes, batch_times, elapsed, budget, caplog):
    probe, writer = probes
    assert probe.result.errors == [] and writer.result.errors == []
    assert probe.result.samples >= elapsed / PROBE_INTERVAL * 0.5
    assert writer.result.samples >= elapsed / PROBE_INTERVAL * 0.25
    assert probe.result.worst < budget
    assert writer.result.worst < budget
    if connections["default"].vendor == "sqlite":
        slow = sum(1 for t in batch_times if t >= 0.5)
        assert slow <= len(batch_times) * SQLITE_SLOW_BATCH_SHARE
        assert max(batch_times) < SQLITE_BATCH_CEILING
    else:
        assert max(batch_times) < 0.5
    # A retried batch would hide contention behind a fast second attempt.
    assert "Purge batch refused" not in caplog.text


def test_purge_memory_is_flat(perf_db, records, perf_report):
    """A dry run walks every window; its memory must not depend on the number of rows."""
    tenth = PerfRecord.objects.filter(pk__lte=PerfRecord.objects.order_by("pk")[records // 10 - 1].pk)
    delete_in_batches(PerfRecord.objects.filter(pk__lte=0), sleep=0, dry_run=True)  # warm-up, unmeasured
    _, part_peak = peak_memory(lambda: delete_in_batches(tenth, sleep=0, dry_run=True))
    result, all_peak = peak_memory(lambda: delete_in_batches(PerfRecord.objects.all(), sleep=0, dry_run=True))

    assert result.deleted == records
    perf_report.add(
        "purge dry run, peak memory 10% vs all rows",
        f"{part_peak / 1e6:.2f} MB vs {all_peak / 1e6:.2f} MB",
        "all < 2x part + 1 MB",
    )
    assert all_peak < 2 * part_peak + 1_000_000

    purge_registry.register(PurgeTarget("perf", PerfRecord, age_field="last_seen", retention=30))
    out = io.StringIO()
    _, command_peak = peak_memory(
        lambda: call_command("seo_purge", "perf", "--all", "--dry-run", "--sleep", "0", stdout=out, stderr=out)
    )
    perf_report.add("seo_purge --all --dry-run, peak memory", f"{command_peak / 1e6:.2f} MB", "< 2x part + 1 MB")
    assert command_peak < 2 * part_peak + 1_000_000


def test_seo_purge_all_with_probe(perf_db, records, batch_times, perf_report, caplog):
    """``seo_purge <target> --all``: every row, while the probes read and write every 50 ms."""
    caplog.set_level(logging.WARNING, logger="seo_suite")
    purge_registry.register(PurgeTarget("perf", PerfRecord, age_field="last_seen", retention=30))
    began = time.perf_counter()
    with ResponsivenessProbe() as probe, LogWriter() as writer:
        call_command("seo_purge", "perf", "--all", "--no-input", stdout=io.StringIO(), stderr=io.StringIO())
    elapsed = time.perf_counter() - began

    budget = _probe_budget(perf_db)
    _record(perf_report, "purge --all", records, (probe, writer), batch_times, elapsed, budget)
    # Rows the site wrote during the purge are newer than its highest key: they stay.
    assert sorted(PerfRecord.objects.values_list("pk", flat=True)) == sorted(writer.inserted)
    _assert_budgets((probe, writer), batch_times, elapsed, budget, caplog)


def test_retention_purge_of_interleaved_rows(perf_db, records, batch_times, perf_report, caplog):
    """``--older-than``: about half the rows, spread over every key window (the walk's worst case)."""
    cutoff = EPOCH - timedelta(days=182)
    old = PerfRecord.objects.filter(last_seen__lt=cutoff)
    expected = old.count()
    caplog.set_level(logging.WARNING, logger="seo_suite")
    began = time.perf_counter()
    with ResponsivenessProbe() as probe, LogWriter() as writer:
        result = delete_in_batches(old)
    elapsed = time.perf_counter() - began

    budget = _probe_budget(perf_db)
    _record(perf_report, "purge older than, ~50%", records, (probe, writer), batch_times, elapsed, budget)
    assert result.deleted == expected
    assert PerfRecord.objects.count() == records - expected + len(writer.inserted)
    _assert_budgets((probe, writer), batch_times, elapsed, budget, caplog)
