"""Video entries on a 10k sitemap page, on the standard ``sitemap_urls`` data set.

Data: the sitemap data set (``tests/perf/test_sitemap_perf.py``) plus one
``ArticleVideo`` row for every article of the first and the last 10k page (a
watch page lists its own video). Measured against the same page without
videos:

* ``SitemapVideo`` objects built from the item (no query, no storage): the
  package's own cost (cleaning three URLs, text, duration, date; the
  template). Budget +25 %; failure above +100 %; no extra query;
* videos read through ``entry_prefetch_related = ("videos",)`` with
  ``FieldFile.url`` for the thumbnail and the file: what a typical project
  pays, most of it loading 10,000 rows. Reported against the same budget;
  failure above +300 % or any query count but exactly one more;
* a page whose sitemap defines no videos (the default): the video step costs
  <= +10 % against the same page with the step switched off, and no query.

Run::

    SEO_SUITE_PERF_SIZE=large sh scripts/test-databases.sh sqlitewal -- \\
        .venv/bin/python -m pytest -m perf tests/perf/test_sitemap_videos_perf.py -q
"""

from __future__ import annotations

import datetime

import pytest

from seo_suite.sitemaps import SitemapVideo
from tests.perf import test_sitemap_perf
from tests.perf.data import bulk_seed
from tests.perf.harness import count_queries, peak_memory, time_rounds
from tests.perf.test_sitemap_perf import MB, _render, _sitemap

sitemap_data = test_sitemap_perf.sitemap_data  # the fixture, shared with the sitemap perf tests

LIMIT = 10_000
PUBLISHED = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


def _without_videos():
    return _sitemap(LIMIT, image_fields=())


def _without_step():
    """The page as before video entries existed: only the image collector runs."""
    from seo_suite.sitemaps.entries import collect_images

    return _sitemap(LIMIT, image_fields=(), _seo_entry_collectors=(("images", collect_images),))


def _object_videos():
    def videos(self, item):
        return [
            SitemapVideo(
                thumbnail_loc=f"/media/thumbs/{item.pk}.jpg",
                title=item.title,
                description=f"A video about {item.title}.",
                content_loc=f"https://cdn.example.net/videos/{item.pk}.mp4?v=1",  # measures the query check
                duration=300,
                publication_date=PUBLISHED,
            )
        ]

    return _sitemap(LIMIT, image_fields=(), videos=videos)


def _model_videos():
    return _sitemap(
        LIMIT,
        image_fields=(),
        entry_prefetch_related=("videos",),
        videos=lambda self, item: [row.sitemap_video() for row in item.videos.all()],
    )


@pytest.fixture
def video_data(sitemap_data, settings):
    """One video per article on the first and the last 10k page (the measured pages)."""
    from tests.testapp.models import Article, ArticleVideo

    settings.MEDIA_URL = "/media/"
    pages = _without_videos()._seo_pages()
    if pages.num_pages < 2:
        pytest.skip("the data set fits on one page")
    keys = Article.objects.order_by("pk").values_list("pk", flat=True)
    measured = list(keys.filter(pk__lte=pages.bounds[0])) + list(keys.filter(pk__gt=pages.bounds[-1]))
    if (
        ArticleVideo.objects.count() != len(measured)
        or not ArticleVideo.objects.filter(article_id=measured[-1]).exists()
    ):
        queryset = ArticleVideo._base_manager.all()
        queryset._raw_delete(queryset.db)
        bulk_seed(
            ArticleVideo,
            len(measured),
            lambda i, rng: ArticleVideo(
                article_id=measured[i],
                title=f"Video {measured[i]}",
                description="A video of the article.",
                thumbnail=f"thumbs/{measured[i]}.jpg",
                file=f"videos/{measured[i]}.mp4",
                duration=300,
                published_at=PUBLISHED,
            ),
        )
    return pages


CASES = {
    "objects": (_object_videos, 0, 1.0),
    "model": (_model_videos, 1, 3.0),
}


@pytest.mark.parametrize("case", CASES)
def test_videos_cost(video_data, perf_report, case):
    make, extra_queries, failure = CASES[case]
    pages = video_data
    for position, number in (("first", 1), ("last", pages.num_pages)):
        with_videos = time_rounds(lambda n=number: _render(make(), n, pages.bounds), rounds=3).median
        without = time_rounds(lambda n=number: _render(_without_videos(), n, pages.bounds), rounds=3).median
        (rendered, peak), queries = count_queries(
            lambda n=number: peak_memory(lambda: _render(make(), n, pages.bounds))
        )
        _plain, plain_queries = count_queries(lambda n=number: _render(_without_videos(), n, pages.bounds))
        videos = rendered.content.count("<video:video>")
        delta = with_videos / without - 1
        perf_report.add(
            f"10k page, {position}: 1 video per item ({case}) vs none",
            f"{with_videos:.2f} vs {without:.2f} s ({delta:+.0%}); {queries} vs {plain_queries} queries; "
            f"{videos:,} videos; {peak / MB:.0f} MB",
            f"budget +25 %, failure > +{failure:.0%}; +{extra_queries} query",
        )
        assert videos == rendered.content.count("<url>") >= 1000  # one per listed URL, none dropped
        assert queries == plain_queries + extra_queries
        assert delta <= failure


def test_no_videos_cost(video_data, perf_report):
    pages = video_data
    middle = (pages.num_pages + 1) // 2  # no video rows on this page, and the default defines none
    default = time_rounds(lambda: _render(_without_videos(), middle, pages.bounds), rounds=5).median
    skipped = time_rounds(lambda: _render(_without_step(), middle, pages.bounds), rounds=5).median
    _d, queries = count_queries(lambda: _render(_without_videos(), middle, pages.bounds))
    _s, skipped_queries = count_queries(lambda: _render(_without_step(), middle, pages.bounds))
    delta = default / skipped - 1
    perf_report.add(
        "10k page without videos: video step on vs off",
        f"{default:.2f} vs {skipped:.2f} s ({delta:+.0%}); {queries} vs {skipped_queries} queries",
        "<= +10 %, +0 queries",
    )
    assert queries == skipped_queries
    assert delta <= 0.10
