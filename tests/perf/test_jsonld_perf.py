"""Performance of the JSON-LD validator: 100,000 blocks (1,000,000 large), all eight free profiles, 5 % broken.

Budgets: at least 20,000 blocks a second (failure below 5,000), and flat memory: the peak
while validating a stream of blocks does not grow with their number. The rate is measured
without ``tracemalloc``, the memory in a second pass with it. No database.
"""

from __future__ import annotations

import datetime
import json
import time
from collections.abc import Iterator

import pytest

from tests.perf.data import data_size
from tests.perf.harness import peak_memory

pytestmark = pytest.mark.perf

RATE_BUDGET = 20_000.0
RATE_FAILURE = 5_000.0
MEMORY_BUDGET = 5 * 1024 * 1024
PROFILES = ("WebPage", "WebSite", "Organization", "Person", "BreadcrumbList", "Article", "FAQPage", "Product")


class _Item:
    title = headline = name = "Brass lamp"
    full_name = "Jane Doe"
    meta_description = "A lamp made of brass."
    og_image = "/media/lamp.png"
    date_published = datetime.datetime(2026, 5, 7, 8, 0, tzinfo=datetime.timezone.utc)
    updated_at = datetime.datetime(2026, 5, 8, 8, 0, tzinfo=datetime.timezone.utc)
    author_name = "Jane Doe"
    sku = "L1"
    brand = "Acme"
    price = "9.50"
    currency = "EUR"
    availability = "https://schema.org/InStock"
    breadcrumbs = [("Home", "/"), ("Lamps", "/lamps/"), ("Brass lamp", "/lamps/brass/")]
    faqs = [("Is it brass?", "Yes."), ("Does it glow?", "Warmly.")]

    def get_absolute_url(self):
        return "/lamps/brass/"


def _templates(settings) -> list[str]:
    from seo_suite.providers import Context
    from seo_suite.schema import build_profiles, default_serializer

    defaults = {**settings.SEO_SUITE.get("DEFAULTS", {}), "og": {"site_name": "Example"}}
    settings.SEO_SUITE = {**settings.SEO_SUITE, "CANONICAL_DOMAIN": "www.example.com", "DEFAULTS": defaults}
    blocks = build_profiles(PROFILES, _Item(), Context(path="/lamps/brass/"))
    assert len(blocks) == len(PROFILES)
    return [str(default_serializer(block)) for block in blocks]


def _broken(text: str, number: int) -> str:
    """Three kinds of breakage in turn: not JSON, a relative URL, a missing @type."""
    kind = number % 3
    if kind == 0:
        return text[:-1]
    if kind == 1:
        return text.replace('"https://www.example.com/', '"/', 1)
    data = json.loads(text)
    del data["@type"]
    return json.dumps(data)


def _blocks(templates: list[str], count: int) -> Iterator[str]:
    broken = [_broken(text, n) for n, text in enumerate(templates)]
    for number in range(count):
        source = broken if number % 20 == 0 else templates  # 5 %
        yield source[number % len(templates)]


def _validate(templates, count) -> tuple[int, int]:
    from seo_suite.schema.validation import validate_blocks

    findings = bad = 0
    for text in _blocks(templates, count):
        found = validate_blocks([text])
        findings += len(found)
        bad += any(f.severity == "error" for f in found)
    return findings, bad


def test_validation_rate_and_memory(perf_report, settings):
    count = data_size("jsonld_blocks")
    templates = _templates(settings)
    began = time.perf_counter()
    findings, bad = _validate(templates, count)
    seconds = time.perf_counter() - began
    rate = count / seconds
    (_f, _b), peak_small = peak_memory(lambda: _validate(templates, count // 10))
    (_f, _b), peak = peak_memory(lambda: _validate(templates, count))
    perf_report.add("JSON-LD validation rate", f"{rate:,.0f} blocks/s ({seconds:.1f} s, {findings:,} findings)",
                    f">= {RATE_BUDGET:,.0f}/s", f"{count:,} blocks")  # fmt: skip
    memory = f"{peak / 1024:.0f} KB ({peak_small / 1024:.0f} KB at {count // 10:,})"
    perf_report.add("JSON-LD validation peak memory", memory, "flat", f"{count:,} blocks")
    assert bad >= count * 4 // 100  # FAQPage's retired warning is not an error; every broken block is
    assert rate >= RATE_BUDGET
    assert peak < MEMORY_BUDGET and peak < peak_small * 2 + 256 * 1024
