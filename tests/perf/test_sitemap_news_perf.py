"""News sitemap pages and index on the standard ``sitemap_urls`` data set, with a few thousand recent rows.

Data: ``NewsArticle`` rows (``published_at`` indexed) of the ``sitemap_urls``
size (50,000 small, 1,000,000 large). All but :data:`RECENT` are published
before 2026; the last :data:`RECENT` rows (the highest keys, as in a real
newsroom) are spread over the 40 hours before the data set is built, so the
window holds 3 pages of 1,000. Budgets (failure thresholds):

* the window is an index range: the database's plan uses the
  ``published_at`` index (SQLite ``SEARCH ... USING INDEX``, PostgreSQL an
  index scan, MySQL/MariaDB access type ``range`` on that key with an
  estimate of at most ``3 x RECENT`` rows), never a scan of the table;
  The page query itself (``ORDER BY ... LIMIT 1000 OFFSET 2000``) is
  explained too;
* a 1,000-URL page <= 1 s, the index (count and lastmod) <= 100 ms; the same
  query count on every page.

Not asserted, read from the report tables: that page times and query counts
are the same on the small and the large data set (the window reads the
recent rows only).

Run::

    SEO_SUITE_PERF_SIZE=large sh scripts/test-databases.sh sqlitewal -- \\
        .venv/bin/python -m pytest -m perf tests/perf/test_sitemap_news_perf.py -q
"""

from __future__ import annotations

import random
from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone

from tests.perf.data import EPOCH, data_size
from tests.perf.harness import count_queries, peak_memory, time_rounds
from tests.perf.test_sitemap_perf import MB, SITE

RECENT = 3_000
RECENT_SPAN = 40 * 3600  # seconds the recent rows are spread over; the window is 48 hours
_clock = {"now": timezone.now()}


def news_row(i: int, rng: random.Random):
    from tests.testapp.models import NewsArticle

    count = data_size("sitemap_urls")
    if i >= count - RECENT:
        published = _clock["now"] - timedelta(seconds=(count - i) * (RECENT_SPAN // RECENT))
    else:
        published = EPOCH - timedelta(seconds=rng.randrange(10**8))
    return NewsArticle(title=f"News {i}", slug=f"n{i}", published_at=published, updated_at=published)


@pytest.fixture
def news_data(perf_db, perf_dataset):
    from tests.testapp.models import NewsArticle

    _clock["now"] = timezone.now()  # the recent rows are recent when the set is (re)built
    return perf_dataset(NewsArticle, "sitemap_urls", news_row)


def _sitemap():
    from seo_suite.sitemaps import NewsSitemap
    from tests.testapp.models import NewsArticle

    return type(
        "_PerfNews",
        (NewsSitemap,),
        {
            "publication_name": "The Example Times",
            "publication_date_field": "published_at",
            "lastmod_field": "updated_at",
            "items": lambda self: NewsArticle.objects.all(),
        },
    )()


def _render(page):
    from seo_suite.sitemaps.render import render_section_page

    return render_section_page(_sitemap(), page, SITE, "https")


def _plan_uses_index(plan: str) -> bool:
    from tests.testapp.models import NewsArticle

    table = NewsArticle._meta.db_table
    text = plan.replace('"', "").replace("`", "")
    if connection.vendor == "sqlite":
        return "USING INDEX" in text or "USING COVERING INDEX" in text
    if connection.vendor == "postgresql":
        return "Index Scan" in text or "Bitmap Index Scan" in text
    if connection.vendor == "mysql":
        return "published_at" in text and f"ALL {table}" not in text
    pytest.skip(f"no plan rule for {connection.vendor}")


def _mysql_explain(queryset) -> tuple[str, int]:
    """``(access type, estimated rows)`` of the news table in MySQL/MariaDB's plan."""
    sql, params = queryset.query.sql_with_params()
    with connection.cursor() as cursor:
        cursor.execute("EXPLAIN " + sql, params)
        columns = [column[0] for column in cursor.description]
        rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
    (row,) = rows
    return row["type"], int(row["rows"])


@pytest.mark.parametrize("query", ["window", "last page"])
def test_window_uses_the_index(news_data, perf_report, query):
    window = _sitemap()._seo_items()
    assert window.count() == RECENT
    queryset = window if query == "window" else window[2 * 1000 : 3 * 1000]
    plan = queryset.explain()
    detail = plan.splitlines()[0][:120]
    if connection.vendor == "mysql":
        access, rows = _mysql_explain(queryset)
        detail = f"type={access}, rows~{rows:,}"
        assert access == "range" and rows <= 3 * RECENT
    perf_report.add(f"{query} query plan ({news_data:,} rows, {RECENT:,} recent)", detail, "index range, no scan")
    assert _plan_uses_index(plan), plan


def test_pages_and_index(news_data, perf_report):
    sitemap = _sitemap()
    index_time = time_rounds(lambda: _sitemap()._seo_pages(), rounds=5).median
    pages, index_queries = count_queries(lambda: _sitemap()._seo_pages())
    perf_report.add(
        f"news index ({news_data:,} rows)", f"{index_time * 1000:.1f} ms; {index_queries} queries", "<= 100 ms"
    )
    assert pages.num_pages == RECENT // sitemap.limit
    assert index_time <= 0.1
    counts = set()
    for number in range(1, pages.num_pages + 1):
        timing = time_rounds(lambda n=number: _render(n), rounds=3).median
        (rendered, peak), queries = count_queries(lambda n=number: peak_memory(lambda: _render(n)))
        urls = rendered.content.count("<news:news>")
        counts.add(queries)
        perf_report.add(
            f"news page {number} ({news_data:,} rows)",
            f"{timing:.3f} s; {queries} queries; {urls:,} URLs; {peak / MB:.0f} MB",
            "<= 1 s",
        )
        assert urls == sitemap.limit
        assert timing <= 1.0
    assert len(counts) == 1
