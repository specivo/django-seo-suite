"""Sitemap pages, the index and ``seo_sitemap build`` on the standard ``sitemap_urls`` data set.

Data: ``Article`` rows (``updated_at`` indexed), ``SeoPath`` rows for 10 % of
them (half ``noindex``) and ``SeoObject`` rows for another 10 %, with
``OBJECT_MODELS`` listing ``Article``. Budgets (failure thresholds):

* a 10k page <= 3 s and <= 150 MB; a 50k page <= 12 s and <= 400 MB; no more
  queries on the last page than on the first (fewer on a partial page: the
  batched lookups follow the page's fill; one more without cached boundaries,
  for the probe of the page's first key); the last page at most 2x the first;
* the noindex and cross-host filters <= +40 % against the same page without
  them. Resolution itself is needed for ``<loc>`` either way; the cost of
  ``SeoSitemap`` against a plain Django ``Sitemap`` is reported, not budgeted;
* the index at 1M <= 5 s cold, <= 50 ms cached;
* ``build`` at 1M <= 5 min; the memory it holds does not grow from page to page.

Memory is ``tracemalloc``'s peak of Python allocations (on SQLite about 15 %
below the RSS growth; driver buffers are not seen). Run::

    SEO_SUITE_PERF_SIZE=large sh scripts/test-databases.sh sqlitewal -- \\
        .venv/bin/python -m pytest -m perf tests/perf/test_sitemap_perf.py -q
"""

from __future__ import annotations

import random
import types
from datetime import timedelta

import pytest
from django.test import override_settings

from seo_suite.sitemaps.build import SitemapBuilder
from seo_suite.sitemaps.render import render_section_page
from tests.perf.data import EPOCH, bulk_seed, data_size
from tests.perf.harness import count_queries, peak_memory, time_rounds

SITE = types.SimpleNamespace(domain="example.com", name="example.com")
MB = 1024 * 1024


def article_row(i: int, rng: random.Random):
    from tests.testapp.models import Article

    return Article(title=f"Article {i}", slug=f"a{i}", updated_at=EPOCH - timedelta(seconds=rng.randrange(10**7)))


@pytest.fixture
def sitemap_data(perf_db, perf_dataset):
    """Articles plus SeoPath (10 %, half noindex) and SeoObject (another 10 %) rows."""
    from django.apps import apps
    from django.contrib.contenttypes.models import ContentType

    from tests.testapp.models import Article

    if not (apps.is_installed("seo_suite.contrib.seopath") and apps.is_installed("seo_suite.contrib.seoobject")):
        pytest.skip("needs the seopath and seoobject contrib apps")
    from seo_suite.contrib.seoobject.models import SeoObject
    from seo_suite.contrib.seopath.models import SeoPath

    count = perf_dataset(Article, "sitemap_urls", article_row)
    first = Article.objects.order_by("pk").values_list("pk", flat=True).first()
    tenth = count // 10
    if SeoPath.objects.count() != tenth or not SeoObject.objects.filter(object_id=first + 1).exists():
        for model in (SeoPath, SeoObject):
            queryset = model._base_manager.all()
            queryset._raw_delete(queryset.db)
        bulk_seed(
            SeoPath, tenth, lambda i, rng: SeoPath(path=f"/articles/a{i * 10}/", robots="noindex" if i % 2 else "")
        )
        ct = ContentType.objects.get_for_model(Article)
        bulk_seed(
            SeoObject,
            tenth,
            lambda i, rng: SeoObject(content_type=ct, object_id=first + i * 10 + 1, title=f"T{i}"),
        )
    with override_settings(
        SEO_SUITE={
            "OBJECT_MODELS": ["testapp.article"],
            "SITEMAPS": {"articles": "tests.testapp.sitemaps.ArticleSitemap"},
        }
    ):
        yield count


def _sitemap(limit, **attrs):
    from tests.testapp.sitemaps import ArticleSitemap

    return type("_PerfSitemap", (ArticleSitemap,), {"limit": limit, **attrs})()


def _render(sitemap, page, bounds):
    return render_section_page(sitemap, page, SITE, "https", bounds)


@pytest.mark.parametrize("limit", [10_000, 50_000])
def test_section_pages(sitemap_data, perf_report, limit):
    pages = _sitemap(limit)._seo_pages()
    if pages.num_pages < 2:
        pytest.skip("the data set fits on one page")
    budget_s, budget_mb = (3, 150) if limit == 10_000 else (12, 400)
    rounds = 3 if limit == 10_000 else 1
    results = {}
    for label, bounds in (("keyset", pages.bounds), ("offset", None)):
        for position, number in (("first", 1), ("middle", (pages.num_pages + 1) // 2), ("last", pages.num_pages)):
            timing = time_rounds(lambda n=number, b=bounds: _render(_sitemap(limit), n, b), rounds=rounds, warmup=0)
            (_rendered, peak), queries = count_queries(
                lambda n=number, b=bounds: peak_memory(lambda: _render(_sitemap(limit), n, b))
            )
            results[(label, position)] = (timing.median, queries)
            perf_report.add(
                f"page {limit:,} ({label}), {position} page {number}",
                f"{timing.median:.2f} s, {queries} queries, {peak / MB:.0f} MB",
                f"<= {budget_s} s, <= {budget_mb} MB",
            )
            assert timing.median <= budget_s
            assert peak <= budget_mb * MB
        # Without boundaries, pages after the first add one key-only probe for their first key.
        assert results[(label, "last")][1] <= results[(label, "first")][1] + (label == "offset")
        assert results[(label, "last")][0] <= 2 * results[(label, "first")][0] + 0.05


def test_noindex_filter_cost(sitemap_data, perf_report):
    pages = _sitemap(10_000)._seo_pages()
    with_filter = time_rounds(lambda: _render(_sitemap(10_000), 1, pages.bounds), rounds=3).median
    without = time_rounds(
        lambda: _render(_sitemap(10_000, exclude_noindex=False, exclude_cross_host_canonical=False), 1, pages.bounds),
        rounds=3,
    ).median
    delta = with_filter / without - 1
    perf_report.add(
        "10k page, noindex and cross-host filter on vs off",
        f"{with_filter:.2f} vs {without:.2f} s ({delta:+.0%})",
        "<= +40 %",
    )
    assert delta <= 0.4

    from django.contrib.sitemaps import Sitemap
    from django.template.loader import render_to_string

    from tests.testapp.models import Article

    class _Plain(Sitemap):
        limit = 10_000

        def items(self):
            return Article.objects.order_by("pk")

        def lastmod(self, item):
            return item.updated_at

    plain = time_rounds(
        lambda: render_to_string("seo_suite/sitemap.xml", {"urlset": _Plain().get_urls(1, SITE, "https")}), rounds=3
    ).median
    perf_report.add(
        "10k page, SeoSitemap vs plain Django Sitemap", f"{with_filter:.2f} vs {plain:.2f} s", "reported only"
    )


def test_index(sitemap_data, perf_report, client, settings):
    from django.core.cache import cache

    settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAP_CACHE_TTL": 600}
    cache.clear()
    (response, queries) = count_queries(lambda: client.get("/sitemap.xml"))
    assert response.status_code == 200
    cold = time_rounds(lambda: (cache.clear(), client.get("/sitemap.xml")), rounds=2, warmup=0).median
    cached = time_rounds(lambda: client.get("/sitemap.xml"), rounds=5).median
    entries = response.content.count(b"<sitemap>")
    perf_report.add(
        f"index, {entries} pages",
        f"cold {cold * 1000:.0f} ms ({queries} queries), cached {cached * 1000:.1f} ms",
        "<= 5 s cold, <= 50 ms cached",
    )
    assert cold <= 5 and cached <= 0.05
    cache.clear()


def _held_per_page(builder) -> list[int]:
    """Python memory still held after each page file is written (``tracemalloc``)."""
    import tracemalloc

    held: list[int] = []
    original = builder._write_page

    def recording(page, result):
        original(page, result)
        held.append(tracemalloc.get_traced_memory()[0])

    builder._write_page = recording
    tracemalloc.start()
    try:
        builder.run()
    finally:
        tracemalloc.stop()
    return held


@pytest.mark.parametrize("compress", [False, True], ids=["xml", "gzip"])
def test_build(sitemap_data, perf_report, tmp_path, compress):
    from seo_suite.sitemaps.build import BuildOptions

    options = BuildOptions(compress=compress)
    timing = time_rounds(lambda: SitemapBuilder(tmp_path, "https://example.com/", options).run(), rounds=1, warmup=0)
    files = len(list(tmp_path.glob("sitemap-articles-*.xml*")))
    _result, peak = peak_memory(SitemapBuilder(tmp_path / "peak", "https://example.com/", options).run)
    held = _held_per_page(SitemapBuilder(tmp_path / "held", "https://example.com/", options))
    growth = held[-1] - held[0]
    perf_report.add(
        f"build ({'gzip' if compress else 'xml'}), {files} page files",
        f"{timing.median:.0f} s; peak {peak / MB:.0f} MB; held after last page - after first {growth / MB:+.1f} MB",
        "<= 300 s; held growth < 4 MB",
    )
    assert timing.median <= 300
    assert growth < 4 * MB
    assert data_size("sitemap_urls") == sitemap_data
