"""Image entries on a 10k sitemap page, on the standard ``sitemap_urls`` data set.

Data: the sitemap data set (``tests/perf/test_sitemap_perf.py``) plus five
``ArticlePhoto`` rows for every article of the first and the last 10k page.
Two ways of listing five images per item are measured against the same page
without images:

* URL strings built from the item (no query, no storage): the package's own
  cost (cleaning, signature check, template). Budget +25 %; failure above
  +100 %; no extra query;
* a gallery read through ``entry_prefetch_related = ("photos",)``, with
  ``FieldFile.url``: what a typical project pays, most of it loading 50,000
  photo rows. Reported against the same budget; failure above +300 % (a query
  per item would be far above) or any query count but exactly one more;
* a page whose items have no images: the image step costs <= +10 % against
  the same page with the step switched off, and no query.

Run::

    SEO_SUITE_PERF_SIZE=large sh scripts/test-databases.sh sqlitewal -- \\
        .venv/bin/python -m pytest -m perf tests/perf/test_sitemap_images_perf.py -q
"""

from __future__ import annotations

import pytest

from tests.perf import test_sitemap_perf
from tests.perf.data import bulk_seed
from tests.perf.harness import count_queries, peak_memory, time_rounds
from tests.perf.test_sitemap_perf import MB, _render, _sitemap

sitemap_data = test_sitemap_perf.sitemap_data  # the fixture, shared with the sitemap perf tests

PHOTOS_PER_ITEM = 5
LIMIT = 10_000


def _photos(item):
    return [photo.image for photo in item.photos.all()]


def _with_images():
    return _sitemap(LIMIT, entry_prefetch_related=("photos",), images=lambda self, item: _photos(item))


def _without_images():
    return _sitemap(LIMIT, image_fields=())


def _without_step():
    """The page as before image entries existed: the extra-entries step is skipped."""
    return _sitemap(LIMIT, image_fields=(), _seo_add_entries=lambda self, *args: None)


@pytest.fixture
def photo_data(sitemap_data, settings):
    """Five photos per article on the first and the last 10k page (the measured pages)."""
    from tests.testapp.models import Article, ArticlePhoto

    settings.MEDIA_URL = "/media/"
    pages = _without_images()._seo_pages()
    if pages.num_pages < 2:
        pytest.skip("the data set fits on one page")
    keys = Article.objects.order_by("pk").values_list("pk", flat=True)
    measured = list(keys.filter(pk__lte=pages.bounds[0])) + list(keys.filter(pk__gt=pages.bounds[-1]))
    if (
        ArticlePhoto.objects.count() != len(measured) * PHOTOS_PER_ITEM
        or not ArticlePhoto.objects.filter(article_id=measured[-1]).exists()
    ):
        queryset = ArticlePhoto._base_manager.all()
        queryset._raw_delete(queryset.db)
        bulk_seed(
            ArticlePhoto,
            len(measured) * PHOTOS_PER_ITEM,
            lambda i, rng: ArticlePhoto(
                article_id=measured[i // PHOTOS_PER_ITEM], image=f"photos/{measured[i // PHOTOS_PER_ITEM]}-{i}.jpg"
            ),
        )
    return pages


def _url_images():
    return _sitemap(
        LIMIT,
        images=lambda self, item: [f"/media/photos/{item.pk}-{n}.jpg" for n in range(PHOTOS_PER_ITEM)],
    )


CASES = {
    "strings": (_url_images, 0, 1.0),
    "gallery": (_with_images, 1, 3.0),
}


@pytest.mark.parametrize("case", CASES)
def test_images_cost(photo_data, perf_report, case):
    make, extra_queries, failure = CASES[case]
    pages = photo_data
    for position, number in (("first", 1), ("last", pages.num_pages)):
        with_images = time_rounds(lambda n=number: _render(make(), n, pages.bounds), rounds=3).median
        without = time_rounds(lambda n=number: _render(_without_images(), n, pages.bounds), rounds=3).median
        (rendered, peak), queries = count_queries(
            lambda n=number: peak_memory(lambda: _render(make(), n, pages.bounds))
        )
        _plain, plain_queries = count_queries(lambda n=number: _render(_without_images(), n, pages.bounds))
        images = rendered.content.count("<image:image>")
        delta = with_images / without - 1
        perf_report.add(
            f"10k page, {position}: {PHOTOS_PER_ITEM} images per item ({case}) vs none",
            f"{with_images:.2f} vs {without:.2f} s ({delta:+.0%}); {queries} vs {plain_queries} queries; "
            f"{images:,} images; {peak / MB:.0f} MB",
            f"budget +25 %, failure > +{failure:.0%}; +{extra_queries} query",
        )
        assert images >= PHOTOS_PER_ITEM * 1000
        assert queries == plain_queries + extra_queries
        assert delta <= failure


def test_no_images_cost(photo_data, perf_report):
    pages = photo_data
    middle = (pages.num_pages + 1) // 2  # no photos on this page
    default = time_rounds(lambda: _render(_sitemap(LIMIT), middle, pages.bounds), rounds=5).median
    skipped = time_rounds(lambda: _render(_without_step(), middle, pages.bounds), rounds=5).median
    _r, queries = count_queries(lambda: _render(_sitemap(LIMIT), middle, pages.bounds))
    _s, skipped_queries = count_queries(lambda: _render(_without_step(), middle, pages.bounds))
    delta = default / skipped - 1
    perf_report.add(
        "10k page without images: image step on vs off",
        f"{default:.2f} vs {skipped:.2f} s ({delta:+.0%}); {queries} vs {skipped_queries} queries",
        "<= +10 %, +0 queries",
    )
    assert queries == skipped_queries
    assert delta <= 0.10
