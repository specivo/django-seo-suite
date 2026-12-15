"""Performance of the 404 log on the standard 404 log data set (100,000 or 1,000,000 rows).

Measured (budgets from the feature design; the failure column is what the asserts check):

- update throughput of known paths from 8 threads, throttle off;
- a burst of 404s from 8 threads: scanner paths, plausible unique paths and repeats on an
  empty table, through the middleware, with the added latency of the log per request;
- the admin changelist (unfiltered, ignored filter, search, sort by hits);
- ``seo_purge notfound --older-than 90`` and ``--all`` while 404s are written and the
  responsiveness probe runs;
- one in-request prune of 500 rows.
"""

from __future__ import annotations

import io
import random
import threading
import time
from datetime import timedelta
from unittest import mock

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connections
from django.http import HttpResponseNotFound
from django.test import Client, RequestFactory, override_settings
from django.utils import timezone

if not apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

from seo_suite.contrib.redirects import notfound  # noqa: E402
from seo_suite.contrib.redirects.middleware import RedirectMiddleware  # noqa: E402
from seo_suite.contrib.redirects.models import NotFoundPath  # noqa: E402
from tests.perf.harness import ResponsivenessProbe  # noqa: E402
from tests.perf.test_harness import _probe_budget  # noqa: E402

pytestmark = pytest.mark.perf

THREADS = 8
#: "now" of the data set: about half the rows are older than the 90-day retention.
NOW = timezone.now()
HOT_SHARE = 10  # one row in ten is a hot path


def notfound_row(i: int, rng: random.Random) -> NotFoundPath:
    path = f"/section-{rng.randrange(50)}/missing-{i}"
    last_seen = NOW - timedelta(seconds=rng.randrange(180 * 24 * 3600))
    return NotFoundPath(
        path_key=notfound.path_key(None, path),
        path=path,
        hits=rng.randrange(1, 1000),
        first_seen=last_seen - timedelta(days=rng.randrange(30)),
        last_seen=last_seen,
        ignored=rng.random() < 0.05,
    )


@pytest.fixture
def log_rows(perf_db, perf_dataset):
    return perf_dataset(NotFoundPath, "notfound", notfound_row)


@pytest.fixture
def log_settings():
    from django.conf import settings

    with override_settings(
        SEO_SUITE={**settings.SEO_SUITE, "NOT_FOUND_LOG": True, "NOT_FOUND_LOG_PRUNE_IN_REQUEST": False}
    ):
        notfound.reset()
        yield
    notfound.reset()


@pytest.fixture
def circuit_opens(monkeypatch):
    """Errors the log swallowed (each opens the circuit)."""
    opened = []
    monkeypatch.setattr(notfound, "_open_circuit", lambda: opened.append(time.monotonic()))
    return opened


def _percentile(values, share):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))]


def _run_threads(worker, count=THREADS):
    errors = []

    def wrapped(n):
        try:
            worker(n)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=wrapped, args=(n,)) for n in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors


def _throughput_budget(connection) -> float:
    return 500.0 if connection.vendor == "sqlite" else 2000.0


def test_update_throughput_of_known_paths(perf_db, log_rows, log_settings, circuit_opens, monkeypatch, perf_report):
    """8 threads add hits to hot paths with the throttle off: one UPDATE by unique key each."""
    monkeypatch.setattr(notfound, "THROTTLE_SECONDS", 0.0)
    monkeypatch.setattr(notfound, "WRITES_PER_MINUTE", 10**7)
    notfound.reset()
    paths = list(
        NotFoundPath.objects.order_by("pk").values_list("path", flat=True)[: max(log_rows // HOT_SHARE, THREADS)]
    )
    per_thread = 500
    factory = RequestFactory()

    def worker(n):
        rng = random.Random(n)
        for _ in range(per_thread):
            notfound.record_not_found(factory.get(rng.choice(paths)), None)

    began = time.perf_counter()
    errors = _run_threads(worker)
    elapsed = time.perf_counter() - began
    rate = THREADS * per_thread / elapsed
    budget = _throughput_budget(perf_db)
    perf_report.add(
        f"404 log: UPDATE throughput, {THREADS} threads, {len(paths):,} hot paths",
        f"{rate:,.0f}/s, {len(circuit_opens)} errors",
        f">= {budget:,.0f}/s",
    )
    assert errors == [] and circuit_opens == []


def test_burst_of_distinct_and_repeated_404s(perf_db, log_settings, circuit_opens, monkeypatch, perf_report):
    """Empty table; scanner paths, plausible unique paths and repeats, through the middleware, 8 threads."""
    NotFoundPath.objects.all()._raw_delete("default")
    per_thread = 5_000  # 40,000 requests: 1/4 scanner, 1/2 unique, 1/4 repeats of 20 paths
    added = []
    real = notfound.record_not_found

    def timed(request, site_id):
        began = time.perf_counter()
        real(request, site_id)
        added.append(time.perf_counter() - began)

    monkeypatch.setattr("seo_suite.contrib.redirects.middleware.record_not_found", timed)
    middleware = RedirectMiddleware(lambda request: HttpResponseNotFound())
    factory = RequestFactory()
    statuses = []

    def worker(n):
        for i in range(per_thread):
            kind = i % 4
            if kind == 0:
                path = f"/wp-content/plugins/x{n}-{i}.php"
            elif kind == 3:
                path = f"/old-link-{i % 20}"
            else:
                path = f"/blog/post-{n}-{i}"
            statuses.append(middleware(factory.get(path)).status_code)

    began = time.perf_counter()
    errors = _run_threads(worker)
    elapsed = time.perf_counter() - began
    rows = NotFoundPath.objects.count()
    allowed = notfound.NEW_ROWS_PER_MINUTE * (1 + elapsed / 60.0) + 1
    p99 = _percentile(added, 0.99)
    perf_report.add(
        f"404 log: burst of {THREADS * per_thread:,} 404s, {THREADS} threads",
        f"{elapsed:.1f} s, {rows} rows, added p50/p99/worst {_percentile(added, 0.5) * 1000:.2f}/"
        f"{p99 * 1000:.2f}/{max(added) * 1000:.1f} ms, {len(circuit_opens)} errors",
        f"rows <= {allowed:.0f}; p99 <= 10 ms",
    )
    assert errors == [] and set(statuses) == {404}
    assert rows <= allowed
    assert p99 < 0.05
    assert circuit_opens == []
    NotFoundPath.objects.all()._raw_delete("default")


def test_admin_changelist(perf_db, log_rows, perf_report):
    from django.contrib.auth import get_user_model

    user, _ = get_user_model().objects.get_or_create(
        username="perf-admin", defaults={"is_staff": True, "is_superuser": True}
    )
    client = Client()
    client.force_login(user)
    url = "/admin/seo_suite_redirects/notfoundpath/"
    worst = 0.0
    for label, params in (
        ("unfiltered", {}),
        ("ignored filter", {"ignored": "yes"}),
        ("search", {"q": "missing-12345"}),
        ("sort by hits", {"o": "-3"}),
    ):
        client.get(url, params)  # warm-up
        began = time.perf_counter()
        response = client.get(url, params)
        took = time.perf_counter() - began
        worst = max(worst, took)
        assert response.status_code == 200
        perf_report.add(f"404 log admin: {label}", f"{took * 1000:.0f} ms", "<= 2 s at 1M, <= 300 ms at 50k")
    user.delete()
    assert worst < 5.0


class SiteLoop:
    """404s on hot and new paths through the log, every 50 ms, while a purge runs; waits recorded."""

    def __init__(self, paths):
        self.paths = paths
        self.waits = []
        self._stop = threading.Event()
        self._rng = random.Random(7)
        self._factory = RequestFactory()

    def __enter__(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stop.set()
        self._thread.join()

    def _run(self):
        try:
            n = 0
            while not self._stop.wait(0.05):
                n += 1
                path = self._rng.choice(self.paths) if n % 2 else f"/new-during-purge-{n}"
                began = time.perf_counter()
                notfound.record_not_found(self._factory.get(path), None)
                self.waits.append(time.perf_counter() - began)
        finally:
            connections["default"].close()


def _wait_budget(connection) -> float:
    if connection.vendor != "sqlite":
        return 0.5
    return _probe_budget(connection)  # 1 s with WAL, 2 s without


@pytest.mark.parametrize("mode", ["older-than", "all"])
def test_purge_while_the_site_logs(
    perf_db, log_rows, log_settings, circuit_opens, monkeypatch, perf_dataset, perf_report, mode
):
    monkeypatch.setattr(notfound, "THROTTLE_SECONDS", 0.0)
    monkeypatch.setattr(notfound, "WRITES_PER_MINUTE", 10**7)
    notfound.reset()
    paths = list(NotFoundPath.objects.order_by("-pk").values_list("path", flat=True)[:1000])
    args = ["--older-than", "90"] if mode == "older-than" else ["--all", "--no-input"]
    began = time.perf_counter()
    with ResponsivenessProbe() as probe, SiteLoop(paths) as loop:
        call_command("seo_purge", "notfound", *args, stdout=io.StringIO(), stderr=io.StringIO())
    elapsed = time.perf_counter() - began
    perf_dataset.invalidate(NotFoundPath)
    budget = _wait_budget(perf_db)
    worst = max(max(loop.waits, default=0), probe.result.worst)
    perf_report.add(
        f"404 log: seo_purge notfound --{mode} with 404 writes",
        f"{elapsed:.1f} s; worst 404 write {max(loop.waits, default=0):.3f} s, probe {probe.result.worst:.3f} s, "
        f"{len(loop.waits)} writes, {len(circuit_opens)} errors",
        f"worst wait <= {budget:g} s",
    )
    assert probe.result.errors == []
    assert loop.waits, "the site loop wrote nothing"
    assert worst < 5.0
    assert circuit_opens == []


def test_in_request_prune_of_500_rows(perf_db, log_rows, perf_dataset, perf_report):
    from django.conf import settings

    with override_settings(SEO_SUITE={**settings.SEO_SUITE, "NOT_FOUND_LOG_RETENTION_DAYS": 90}):
        with mock.patch.object(notfound, "_prune_slot_free", return_value=True):
            began = time.perf_counter()
            deleted = notfound.prune("default", limit=notfound.PRUNE_ROWS)
            took = time.perf_counter() - began
    perf_dataset.invalidate(NotFoundPath)
    perf_report.add("404 log: in-request prune", f"{deleted} rows in {took * 1000:.0f} ms", "<= 100 ms")
    assert deleted == notfound.PRUNE_ROWS
    assert took < 0.5
