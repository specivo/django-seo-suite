"""Performance of the IndexNow queue (``seo_suite.contrib.indexnow``) with a fake transport.

Data: the standard purge size (100,000 or 1,000,000 queued rows), spread over three
sitemap sections of ``Article`` rows (one article per queued row). Measured:

- claim and build one batch of 10,000 rows: time, queries, peak Python memory;
- drain the whole queue to empty;
- ``delete_in_batches`` over the queue (``seo_purge indexnow --all``) while the
  responsiveness probe runs.

Budgets from the feature design. No request leaves the machine (``FakeOpener``).
"""

from __future__ import annotations

import time

import pytest
from django.apps import apps
from django.conf import settings
from django.test import override_settings

if not apps.is_installed("seo_suite.contrib.indexnow"):
    pytest.skip("seo_suite.contrib.indexnow is not installed", allow_module_level=True)

from seo_suite.contrib.indexnow import sending  # noqa: E402
from seo_suite.contrib.indexnow.enqueue import dedupe_key  # noqa: E402
from seo_suite.contrib.indexnow.models import PendingUrl  # noqa: E402
from seo_suite.indexnow import client as client_module  # noqa: E402
from seo_suite.maintenance import delete_in_batches  # noqa: E402
from seo_suite.sitemaps import SeoSitemap  # noqa: E402
from tests.indexnow_helpers import FakeOpener, indexnow_settings  # noqa: E402
from tests.perf.data import BATCH_SIZE, data_size  # noqa: E402
from tests.perf.harness import ResponsivenessProbe, count_queries, peak_memory  # noqa: E402
from tests.perf.test_harness import _probe_budget  # noqa: E402
from tests.testapp.models import Article  # noqa: E402

pytestmark = pytest.mark.perf

SECTIONS = 3


def _section_class(index: int):
    return type(f"Section{index}", (SeoSitemap,), {"items": lambda self: Article.objects.filter(title=f"s{index}")})


SITEMAPS = {f"s{index}": _section_class(index) for index in range(SECTIONS)}


def _seed(count: int) -> None:
    """``count`` articles and one queued row each; replaces what the tables held."""
    for model in (PendingUrl, Article):
        queryset = model._base_manager.all()
        queryset._raw_delete(queryset.db)
    for start in range(0, count, BATCH_SIZE):
        size = min(BATCH_SIZE, count - start)
        Article.objects.bulk_create(
            [Article(title=f"s{(start + i) % SECTIONS}", slug=f"a{start + i}") for i in range(size)],
            batch_size=BATCH_SIZE,
        )
    first = Article.objects.order_by("pk").values_list("pk", flat=True).first()
    rows = Article.objects.filter(pk__gte=first).order_by("pk").values_list("pk", "title")
    batch = []
    for pk, title in rows.iterator(chunk_size=2000):
        batch.append(
            PendingUrl(
                dedupe_key=dedupe_key(title, "testapp.article", str(pk)),
                section=title,
                object_label="testapp.article",
                object_pk=str(pk),
            )
        )
        if len(batch) == BATCH_SIZE:
            PendingUrl.objects.bulk_create(batch, batch_size=BATCH_SIZE)
            batch = []
    if batch:
        PendingUrl.objects.bulk_create(batch, batch_size=BATCH_SIZE)


@pytest.fixture
def queue(perf_db, monkeypatch):
    count = data_size("purge")
    monkeypatch.setattr(client_module, "OPENER", FakeOpener())
    with override_settings(SEO_SUITE=indexnow_settings({**settings.SEO_SUITE, "SITEMAPS": SITEMAPS})):
        _seed(count)
        yield count
    for model in (PendingUrl, Article):
        queryset = model._base_manager.all()
        queryset._raw_delete(queryset.db)


def _drain_budget(connection) -> float:
    return 60.0 if connection.vendor == "sqlite" else 30.0


def test_claim_and_build_one_batch(queue, perf_report):
    started = time.perf_counter()
    (report, queries), peak = peak_memory(lambda: count_queries(sending.send_batch))
    elapsed = time.perf_counter() - started
    assert report.urls_sent == sending.BATCH_ROWS and report.requests == 1
    # Queries grow with the batch, not the table: lookups, resolution and deletes per 500 keys.
    query_budget = 8 + 5 * (sending.BATCH_ROWS // 500)
    perf_report.add("claim + build + send one 10k batch: time", f"{elapsed:.2f} s", "<= 5 s")
    perf_report.add("  queries", str(queries), f"<= {query_budget}")
    perf_report.add("  peak Python memory", f"{peak / 1e6:.1f} MB", "<= 80 MB")
    assert queries <= query_budget
    assert peak <= 80e6
    assert elapsed <= 5.0


@pytest.mark.parametrize("batch", [1_000, 2_500])
def test_claim_and_build_a_smaller_batch(queue, perf_report, batch):
    """The batch size preference keeps the per-chunk budget: 8 + 5 queries per 500 rows."""
    from seo_suite import preferences

    preferences.set_value("INDEXNOW_BATCH_SIZE", batch)
    try:
        started = time.perf_counter()
        report, queries = count_queries(sending.send_batch)
        elapsed = time.perf_counter() - started
    finally:
        preferences.clear_value("INDEXNOW_BATCH_SIZE")
    assert report.urls_sent == batch and report.requests == 1
    query_budget = 8 + 5 * (batch // 500)
    perf_report.add(f"claim + build + send one {batch:,} batch (preference): time", f"{elapsed:.2f} s", "<= 5 s")
    perf_report.add("  queries", str(queries), f"<= {query_budget}")
    assert queries <= query_budget and elapsed <= 5.0


def test_drain_to_empty(queue, perf_db, perf_report):
    started = time.perf_counter()
    report = sending.send(max_seconds=None)
    elapsed = time.perf_counter() - started
    perf_report.add(
        "drain the queue to empty", f"{elapsed:.1f} s ({report.urls_sent} URLs)", f"<= {_drain_budget(perf_db):.0f} s"
    )
    assert PendingUrl.objects.count() == 0 and report.urls_sent == queue
    assert elapsed <= _drain_budget(perf_db)


def test_purge_with_probe(queue, perf_db, perf_report):
    with ResponsivenessProbe() as probe:
        result = delete_in_batches(PendingUrl.objects.all())
    perf_report.add(
        "purge the queue (delete_in_batches): total / probe worst",
        f"{result.elapsed:.1f} s / {probe.result.worst:.3f} s",
        f"probe < {_probe_budget(perf_db):.0f} s",
    )
    assert result.done and PendingUrl.objects.count() == 0
    assert not probe.result.errors
    assert probe.result.worst < _probe_budget(perf_db)
