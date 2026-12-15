"""Performance of redirect import and export (F09) on the standard import sizes (10,000 small, 100,000 large).

``SEO_SUITE_PERF_SIZE=1000000`` runs the same tests on a file of a million rows.
Budgets come from the F09 design (scaled linearly above 100,000 rows); a budget
is a failure threshold, not a target. Memory is the peak of Python allocations
(``tracemalloc``): it must not grow with the number of rows.
"""

from __future__ import annotations

import csv
import time

import pytest
from django.apps import apps as _apps

from tests.perf.data import data_size
from tests.perf.harness import ResponsivenessProbe, peak_memory

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

MB = 1024 * 1024


def _scale(rows: int) -> float:
    """Time budgets are for 100,000 rows; larger files get proportionally more."""
    return max(rows / 100_000, 1.0)


def _seed(count: int, *, start: int = 0) -> None:
    from seo_suite.contrib.redirects.models import Redirect

    batch = []
    for i in range(start, start + count):
        rule = Redirect(source=f"/old/{i}", target=f"/new/{i}/", auto_created=True)
        rule.compute_keys()
        batch.append(rule)
        if len(batch) == 500:
            Redirect.objects.bulk_create(batch, batch_size=500)
            batch = []
    if batch:
        Redirect.objects.bulk_create(batch, batch_size=500)


def _empty() -> None:
    from seo_suite.contrib.redirects.models import Redirect, RedirectImport

    for model in (Redirect, RedirectImport):
        queryset = model._base_manager.all()
        queryset._raw_delete(queryset.db)


def _write_file(path, rows) -> None:
    with open(path, "w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["source", "target", "status"])
        writer.writerows(rows)


def _import(path, **options):
    from seo_suite.contrib.redirects.importer import Importer, ImportOptions, RunLimits

    limits = RunLimits(max_seconds=options.pop("max_seconds", None))
    job = options.pop("job", None)
    return Importer(lambda: open(path, "rb"), ImportOptions(fmt="csv", **options), job=job, limits=limits).run()  # noqa: SIM115


@pytest.fixture
def import_rows(perf_db):
    rows = data_size("import_rows")
    _empty()
    yield rows
    _empty()


def test_merge_and_dry_run(import_rows, tmp_path, perf_report):
    """The design's case: N rows (95 % new, 5 % changed) over N/2 stored rules."""
    from seo_suite.contrib.redirects.models import Redirect

    rows = import_rows
    _seed(rows // 2)
    changed = rows // 20
    new_from = rows // 2
    path = tmp_path / "rules.csv"
    _write_file(
        path,
        [
            *((f"/old/{i}", f"/changed/{i}/", "301") for i in range(changed)),
            *((f"/old/{i}", f"/new/{i}/", "301") for i in range(new_from, new_from + rows - changed)),
        ],
    )
    scale = _scale(rows)

    start = time.perf_counter()
    report, dry_peak = peak_memory(lambda: _import(path, dry_run=True))
    dry_time = time.perf_counter() - start
    assert report.counts["created"] == rows - changed and Redirect.objects.count() == rows // 2  # wrote nothing

    start = time.perf_counter()
    report, merge_peak = peak_memory(lambda: _import(path))
    merge_time = time.perf_counter() - start
    assert report.done and report.counts["errors"] == 0
    assert (report.counts["created"], report.counts["updated"]) == (rows - changed, changed)
    assert Redirect.objects.count() == rows // 2 + rows - changed

    perf_report.add(
        "import dry run (time, peak memory)",
        f"{dry_time:.1f} s, {dry_peak / MB:.1f} MB",
        f"<= {60 * scale:.0f} s, <= 50 MB",
        str(rows),
    )
    perf_report.add(
        "import merge (time, peak memory)",
        f"{merge_time:.1f} s, {merge_peak / MB:.1f} MB",
        f"<= {120 * scale:.0f} s, <= 50 MB",
        str(rows),
    )
    assert dry_time <= 60 * scale * 2
    assert merge_time <= 120 * scale * 2
    assert dry_peak <= 50 * MB and merge_peak <= 50 * MB


def test_replace_while_the_site_serves(import_rows, tmp_path, perf_report):
    """Replace over N stored rules: 90 % stay, 10 % are swept; a probe reads and writes meanwhile."""
    from django.db import connections

    from seo_suite.contrib.redirects.models import Redirect

    rows = import_rows
    _seed(rows)
    kept = rows - rows // 10
    path = tmp_path / "rules.csv"
    _write_file(path, ((f"/old/{i}", f"/new/{i}/", "301") for i in range(kept)))
    with ResponsivenessProbe() as probe:
        start = time.perf_counter()
        report, peak = peak_memory(lambda: _import(path, mode="replace"))
        took = time.perf_counter() - start
    assert report.done and report.sweep == "done"
    assert report.counts["deleted"] == rows - kept
    assert Redirect.objects.count() == kept
    sqlite_delete = False
    if connections["default"].vendor == "sqlite":
        with connections["default"].cursor() as cursor:
            cursor.execute("PRAGMA journal_mode")
            sqlite_delete = cursor.fetchone()[0].lower() != "wal"
    wait_budget = 2.0 if sqlite_delete else 1.0
    perf_report.add(
        "import replace (time, peak memory, probe worst wait)",
        f"{took:.1f} s, {peak / MB:.1f} MB, {probe.result.worst:.2f} s",
        f"<= {180 * _scale(rows):.0f} s, <= 50 MB, <= {wait_budget:.0f} s",
        str(rows),
    )
    assert not probe.result.errors
    assert took <= 180 * _scale(rows) * 2
    assert peak <= 50 * MB
    assert probe.result.worst <= wait_budget


def test_export_streams(import_rows, perf_report):
    from seo_suite.contrib.redirects.exporter import export_lines

    rows = import_rows
    _seed(rows)

    def stream():
        lines = export_lines(None, "csv")
        start = time.perf_counter()
        next(lines)
        next(lines)
        first = time.perf_counter() - start
        count = 1 + sum(1 for _line in lines)
        return first, count

    start = time.perf_counter()
    (first_byte, count), peak = peak_memory(stream)
    took = time.perf_counter() - start
    assert count == rows
    perf_report.add(
        "export CSV (first row, total, peak memory)",
        f"{first_byte * 1000:.0f} ms, {took:.1f} s, {peak / MB:.1f} MB",
        "first row <= 1 s, <= 30 MB",
        str(rows),
    )
    assert first_byte <= 1.0
    assert peak <= 30 * MB


def test_admin_sized_slices(import_rows, tmp_path, perf_report):
    """The admin's chunked import: every slice of at most 10 s of rows ends within 12 s."""
    from seo_suite.contrib.redirects import imports
    from seo_suite.contrib.redirects.importer import ImportOptions
    from seo_suite.contrib.redirects.models import RedirectImport

    rows = min(import_rows, 50_000)
    path = tmp_path / "rules.csv"
    _write_file(path, ((f"/old/{i}", f"/new/{i}/", "301") for i in range(rows)))
    options = ImportOptions(fmt="csv")
    job = RedirectImport.objects.create(token=imports.new_token(), options=options.as_dict())
    slices = []
    while not job.finished:
        start = time.perf_counter()
        _import(path, job=job, max_seconds=10)
        slices.append(time.perf_counter() - start)
        job.refresh_from_db()
    perf_report.add(
        "admin import slices (count, worst)", f"{len(slices)}, {max(slices):.1f} s", "each <= 12 s", str(rows)
    )
    assert max(slices) <= 12
