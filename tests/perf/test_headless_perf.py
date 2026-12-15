"""Micro-benchmark of ``to_data`` (headless data).

Run: ``.venv/bin/python -m pytest -m perf tests/perf/test_headless_perf.py -q -s``.
Budgets: ``to_data`` of typical metadata (5 JSON-LD blocks, 4 hreflang entries,
full og and twitter) at most 50 µs, of a large one (50 blocks) at most 500 µs,
and typical ``to_data`` at most 10 % of a ``resolve_data`` call served from the
resolution cache. ``to_data`` reads no database; the cached resolution reads
none either, so the database the run uses does not change the numbers.
"""

from __future__ import annotations

import datetime
import time

import pytest
from django.test import RequestFactory, override_settings

from seo_suite.headless import resolve_data, to_data
from seo_suite.metadata import HreflangAlt, SeoMetadata

ROUNDS = 5


def _block(index: int) -> dict:
    return {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": f"Headline {index}",
        "description": "A description of the article that is a sentence long.",
        "datePublished": datetime.datetime(2026, 12, 15, 10, index % 60, tzinfo=datetime.timezone.utc),
        "author": {"@type": "Person", "name": "Ann Example", "url": "https://example.com/ann/"},
        "image": ["https://example.com/a.png", "https://example.com/b.png"],
        "mainEntityOfPage": f"https://example.com/articles/{index}/",
    }


def _metadata(blocks: int):
    return SeoMetadata.partial(
        title="A typical page",
        title_suffix=" | Example",
        h1="A typical page",
        meta_description="A description of the page, about one sentence long.",
        robots="index, follow, max-image-preview:large",
        canonical_url="https://example.com/page/",
        hreflang=[HreflangAlt(code, f"https://example.com/{code}/page/") for code in ("en", "ru", "th", "x-default")],
        og={"type": "article", "site_name": "Example", "image": "https://example.com/og.png", "locale": "en_US"},
        twitter={"site": "@example", "creator": "@ann"},
        jsonld=[_block(index) for index in range(blocks)],
    ).finalize()


def _per_call(fn, iterations: int) -> float:
    best = float("inf")
    for _round in range(ROUNDS):
        start = time.perf_counter()
        for _ in range(iterations):
            fn()
        best = min(best, (time.perf_counter() - start) / iterations)
    return best


def test_to_data_budgets():
    typical, large = _metadata(5), _metadata(50)
    typical_time = _per_call(lambda: to_data(typical), 2_000)
    large_time = _per_call(lambda: to_data(large), 200)
    print(f"\nto_data: typical {typical_time * 1e6:.1f} µs (budget 50)", end="")
    print(f", 50 blocks {large_time * 1e6:.1f} µs (budget 500)")
    assert typical_time <= 50e-6
    assert large_time <= 500e-6


@pytest.mark.django_db
def test_share_of_a_cached_resolution():
    from seo_suite.context import resolve_seo
    from tests.testapp.models import Author, Post

    post = Post.objects.create(title="A typical post", slug="typical", author=Author.objects.create(name="Ann"))
    request = RequestFactory().get("/posts/typical/")
    settings = {"CACHE_TTL": 300, "DEFAULTS": {"robots": "index,follow", "og": {"type": "website"}}}
    with override_settings(SEO_SUITE=settings):
        metadata = resolve_seo(request, obj=post)  # fills the resolution cache
        cached_call = _per_call(lambda: resolve_data(request, obj=post), 1_000)
    to_data_time = _per_call(lambda: to_data(metadata), 1_000)
    share = to_data_time / cached_call
    print(f"\ncached resolve_data {cached_call * 1e6:.1f} µs, ", end="")
    print(f"of which to_data {to_data_time * 1e6:.1f} µs = {share:.1%}")
    assert share <= 0.10
