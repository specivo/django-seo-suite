"""``seo_sitemap explain`` and ``coverage`` on the standard ``sitemap_urls`` data set (1M rows large).

Same data as ``test_sitemap_perf.py``: ``Article`` rows, ``SeoPath`` rows for 10 %
of them (half ``noindex``) and ``SeoObject`` rows for another 10 %. Budgets
(failure thresholds):

* explain without ``find_item``, the last item (a full scan): <= 1.5 s per 100k
  items scanned, <= 100 MB peak;
* explain with ``find_item``: <= 150 ms (the page number is one ``COUNT`` of
  the keys before the item: about 70 ms for the last of 1M rows on MySQL);
* coverage of every item: <= 120 s per 1M items (one batched resolution per
  1,000 items), <= 100 MB peak, and the peak does not grow with the number of
  items read (a run over a tenth of the items against a run over all of them);
* every statement either run sends is a read.

Memory is ``tracemalloc``'s peak of Python allocations. Run::

    SEO_SUITE_PERF_SIZE=large sh scripts/test-databases.sh sqlitewal mysql -- \\
        .venv/bin/python -m pytest -m perf tests/perf/test_sitemap_explain_perf.py -q
"""

from __future__ import annotations

from collections import Counter

from django.db import connection
from django.test import override_settings

from seo_suite.sitemaps import SeoSitemap
from seo_suite.sitemaps.coverage import coverage
from seo_suite.sitemaps.explain import explain
from seo_suite.sitemaps.inspection import CHUNK_SIZE, Scope, parse_target, read_only
from tests.perf.harness import peak_memory, time_rounds
from tests.perf.test_sitemap_perf import sitemap_data  # noqa: F401 - fixture

MB = 1024 * 1024
SECTIONS = {"articles": "tests.perf.test_sitemap_explain_perf.ArticleSitemap"}


class ArticleSitemap(SeoSitemap):
    def items(self):
        from tests.testapp.models import Article

        return Article.objects.all()


class FindingSitemap(ArticleSitemap):
    def find_item(self, path):
        from tests.testapp.models import Article

        return Article.objects.filter(slug=path.strip("/").rsplit("/", 1)[-1]).first()


def _settings(section):
    return override_settings(
        SEO_SUITE={
            "CANONICAL_DOMAIN": "example.com",
            "OBJECT_MODELS": ["testapp.article"],
            "SITEMAPS": {"articles": section},
        }
    )


def _explain(path):
    with read_only():
        return explain(parse_target(path))


def _last_path():
    from tests.testapp.models import Article

    return Article.objects.order_by("-pk").first().get_absolute_url()


def _only_reads(fn):
    """``(fn(), statements sent)``, asserting each is a read; keeps only first words, so memory stays flat."""
    words = Counter()

    def count(execute, sql, params, many, context):
        words[str(sql).lstrip(" (").split(None, 1)[0].upper()] += 1
        return execute(sql, params, many, context)

    with connection.execute_wrapper(count):
        result = fn()
    assert set(words) <= {"SELECT", "SAVEPOINT", "RELEASE"}, words
    return result, sum(words.values())


def test_explain_scan(sitemap_data, perf_report):  # noqa: F811 - the imported fixture
    count = sitemap_data
    path = _last_path()
    with _settings(ArticleSitemap):
        timing = time_rounds(lambda: _explain(path), rounds=1, warmup=0)
        (report, peak), queries = _only_reads(lambda: peak_memory(lambda: _explain(path)))
    section = report.sections[0]
    assert section.found and section.scanned == count and section.listed
    per_100k = timing.median / count * 100_000
    perf_report.add(
        f"explain, last of {count:,} items, scan",
        f"{timing.median:.2f} s ({per_100k:.2f} s per 100k), {queries} queries, {peak / MB:.0f} MB",
        "<= 1.5 s per 100k, <= 100 MB",
    )
    assert per_100k <= 1.5
    assert queries <= count // CHUNK_SIZE + 20  # one per chunk, not per item
    assert peak <= 100 * MB


def test_explain_find_item(sitemap_data, perf_report):  # noqa: F811
    path = _last_path()
    with _settings(FindingSitemap):
        _explain(path)  # warm caches (content types)
        timing = time_rounds(lambda: _explain(path), rounds=5, warmup=1)
        report, queries = _only_reads(lambda: _explain(path))
    assert report.sections[0].search == "find_item" and report.sections[0].listed
    perf_report.add("explain with find_item()", f"{timing.median * 1000:.0f} ms, {queries} queries", "<= 150 ms")
    assert timing.median <= 0.15
    assert queries <= 20


def _coverage(limit=None):
    with read_only():
        return coverage(parse_target("/"), Scope(limit=limit))


def test_coverage(sitemap_data, perf_report):  # noqa: F811
    count = sitemap_data
    with _settings(ArticleSitemap):
        (tenth, tenth_peak), _queries = _only_reads(lambda: peak_memory(lambda: _coverage(limit=count // 10)))
        timing = time_rounds(lambda: _coverage(), rounds=1, warmup=0)
        (report, peak), queries = _only_reads(lambda: peak_memory(lambda: _coverage()))
    reasons, _warnings, items, urls = report.totals()
    assert report.complete and items == count and urls == count
    assert reasons["noindex"] == count // 20
    per_million = timing.median / count * 1_000_000
    perf_report.add(
        f"coverage, {count:,} items",
        f"{timing.median:.1f} s ({per_million:.0f} s per 1M), {queries} queries, {peak / MB:.1f} MB "
        f"(a tenth of the items: {tenth_peak / MB:.1f} MB)",
        "<= 120 s per 1M, <= 100 MB, flat",
    )
    assert per_million <= 120
    assert queries <= count // CHUNK_SIZE * 6 + 20  # items and each provider's batch per chunk, not per item
    assert peak <= 100 * MB
    assert peak <= tenth_peak * 1.5 + 4 * MB
