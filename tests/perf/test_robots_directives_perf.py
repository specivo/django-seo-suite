"""Micro-benchmark of robots parsing and finalize (no database).

Run: ``.venv/bin/python -m pytest -m perf tests/perf/test_robots_directives_perf.py -q -s``.
Budgets: a parse + serialise without the parse cache under 10 µs for the common
values; the finalize step of a default-settings resolution at most 5 % slower
with normalisation than with the 0.4.0 pass-through (the parse cache is warm on
a real site, so that is the number that matters).
"""

from __future__ import annotations

import time

from seo_suite import metadata
from seo_suite.metadata import SeoMetadata
from seo_suite.robots import RobotsDirectives, _parse_cached

COMMON = ("index,follow", "noindex,nofollow", "noindex, follow", "none", "index, follow, max-image-preview:large")
WORST = (
    "NoIndex , follow, nosnippet, max-snippet:50, max-snippet:-1, max-image-preview:LARGE, max-image-preview:none, "
    "max-video-preview:30, noimageindex, notranslate, indexifembedded, "
    "unavailable_after: Friday, 25-Jun-10 15:00:00 GMT, noarchive, x-custom:value"
)
ITERATIONS = 100_000


def _per_call(fn, iterations: int) -> float:
    start = time.perf_counter()
    for _ in range(iterations):
        fn()
    return (time.perf_counter() - start) / iterations


def _uncached(text: str):
    parse = _parse_cached.__wrapped__
    return lambda: parse(text).serialise()


def test_parse_and_serialise():
    rows = []
    for text in (*COMMON, WORST):
        per_call = _per_call(_uncached(text), ITERATIONS if text in COMMON else ITERATIONS // 10)
        rows.append((text[:40], per_call))
    cached = _per_call(lambda: RobotsDirectives.parse("index,follow").serialise(), ITERATIONS)
    print("\nrobots parse + serialise, per call:")
    for text, per_call in rows:
        print(f"  {text:<42} {per_call * 1e6:8.2f} µs")
    print(f"  {'index,follow (parse cache warm)':<42} {cached * 1e6:8.2f} µs")
    assert all(per_call < 10e-6 for text, per_call in rows[: len(COMMON)])


def test_finalize_overhead(monkeypatch):
    layer = SeoMetadata.partial(title="Page", title_suffix=" | Site", robots="index,follow", og={"type": "website"})
    normalised = min(_per_call(layer.finalize, ITERATIONS // 5) for _round in range(3))
    monkeypatch.setattr(metadata, "_finalize_robots", lambda value: None if value is metadata.UNSET else value)
    passthrough = min(_per_call(layer.finalize, ITERATIONS // 5) for _round in range(3))
    overhead = normalised / passthrough - 1
    print(
        f"\nfinalize: {normalised * 1e6:.2f} µs normalised, {passthrough * 1e6:.2f} µs pass-through, "
        f"overhead {overhead:+.1%}"
    )
    # finalize is a small part of a resolution; the budget is on the whole resolution (5 %).
    assert normalised - passthrough < 2e-6


def test_default_resolution_overhead(monkeypatch):
    """The budget of the design: a default-settings resolution at most 5 % slower."""
    from django.test import RequestFactory

    from seo_suite.providers import Context
    from seo_suite.resolver import Resolver

    class NoProviders(Resolver):
        # Default settings: no path or object rule exists. A provider that queries would fail here
        # (no database in a micro-benchmark) and the run would time its error logging instead.
        def get_provider_layers(self, context):
            return []

    resolver = NoProviders()
    request = RequestFactory().get("/")

    def resolve():
        resolver.compute(Context(request=request))

    def best() -> float:
        return min(_per_call(resolve, ITERATIONS // 20) for _round in range(5))

    normalised = best()
    monkeypatch.setattr(metadata, "_finalize_robots", lambda value: None if value is metadata.UNSET else value)
    passthrough = best()
    overhead = normalised / passthrough - 1
    print(
        f"\ndefault resolution: {normalised * 1e6:.1f} µs normalised, {passthrough * 1e6:.1f} µs pass-through, "
        f"overhead {overhead:+.1%}"
    )
    assert overhead < 0.05
