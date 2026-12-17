"""Performance of the adoption tools: seo_compare at 1,000,000 records a side, seo_snapshot over 100,000 paths.

Budgets (shared hosting, 256-512 MB a process):

- ``seo_compare`` of two files of 1,000,000 records each (100,000 at the small
  size): peak Python memory under 150 MB, and the same order of memory at both
  sizes (the external sort holds a fixed amount, never a dict of every URL).
- ``seo_snapshot`` in-process over 100,000 paths (10,000 small), in chunks of
  ``--limit``: peak memory under 150 MB and at least 50 URLs a second.

Each path of the snapshot renders the package's head (``{% seo_head %}``), so
it runs the resolver and the path-rule lookup on the database under test, each
request inside the rolled-back transaction the command opens.
"""

from __future__ import annotations

import io
import json
import random
import time
from pathlib import Path

import pytest
from django.core.management import call_command
from django.test import override_settings

from tests.perf.data import data_size
from tests.perf.harness import peak_memory

pytestmark = pytest.mark.perf

MEMORY_BUDGET = 150 * 1024 * 1024
SNAPSHOT_RATE_BUDGET = 50.0
SNAPSHOT_CHUNK = 5_000
HOST = "www.example.com"

TITLES = ("Shoes", "Boots", "Sandals", "Socks", "Laces")


def _record(number: int, rng: random.Random, *, after: bool) -> dict:
    """A realistic snapshot record (~700 bytes); about 5 % differ between the sides."""
    changed = after and number % 20 == 0
    slug = f"product-{number:07d}"
    return {
        "schema": 1,
        "url": f"https://{HOST}/shop/{slug}/",
        "status": 404 if after and number % 997 == 0 else 200,
        "x_robots_tag": [],
        "link": [],
        "content_type": "text/html; charset=utf-8",
        "title": f"{TITLES[number % 5]} {number} | Example" + (" new" if changed else ""),
        "titles": 1,
        "description": f"Buy {TITLES[number % 5].lower()} number {number} from the example shop today.",
        "keywords": None,
        "robots": ["noindex"] if changed and number % 40 == 0 else [],
        "bot_robots": {},
        "canonical": f"https://{HOST}/shop/{slug}/",
        "canonicals": 1,
        "hreflang": [["en", f"https://{HOST}/shop/{slug}/"], ["de", f"https://{HOST}/de/shop/{slug}/"]],
        "og": {"og:title": [f"{TITLES[number % 5]} {number}"], "og:image": [f"https://{HOST}/i/{number}.jpg"]},
        "twitter": {},
        "jsonld": [{"types": ["Product"], "hash": f"{rng.getrandbits(256):064x}"}],
        "jsonld_items": [{"type": "Product", "hash": f"{number:064x}", "rich": True, "retired": False}],
        "h1": f"{TITLES[number % 5]} {number}",
        "content": {"words": 240, "hash": f"{number:064x}", "simhash": f"{number * 2654435761 % 2**64:016x}"},
        "internal_links": 40,
        "in_sitemap": True,
        "section": "products",
        "pattern": "/shop/<slug:slug>/",
    }


def _write_side(path: Path, count: int, *, after: bool) -> None:
    rng = random.Random(7 if after else 3)
    order = list(range(count))
    random.Random(11 if after else 5).shuffle(order)  # unsorted input, as a crawl gives it
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"kind": "seo_snapshot", "schema": 1, "robots_txt": ""}) + "\n")
        for number in order:
            handle.write(json.dumps(_record(number, rng, after=after), separators=(",", ":")) + "\n")
        handle.write(json.dumps({"kind": "seo_snapshot_end", "schema": 1, "records": count}) + "\n")


def test_compare_memory_is_bounded(perf_db, perf_report, tmp_path):
    count = data_size("compare_records")
    before, after = tmp_path / "before.jsonl", tmp_path / "after.jsonl"
    _write_side(before, count, after=False)
    _write_side(after, count, after=True)
    events = tmp_path / "events.jsonl"

    def run():
        call_command(
            "seo_compare", str(before), str(after), "--format", "jsonl", "--output", str(events),
            "--tmp-dir", str(tmp_path), "--fail-on", "never", stdout=io.StringIO(), stderr=io.StringIO(),
        )  # fmt: skip

    began = time.perf_counter()
    _result, peak = peak_memory(run)
    seconds = time.perf_counter() - began
    changed = sum(1 for _ in open(events, encoding="utf-8"))
    size_mb = (before.stat().st_size + after.stat().st_size) / 1024 / 1024
    perf_report.add(
        "seo_compare peak memory (tracemalloc)", f"{peak / 1024 / 1024:.1f} MB", "< 150 MB", f"{count:,} a side"
    )
    perf_report.add(
        "seo_compare time (tracing on)",
        f"{seconds:.0f} s, {2 * count / seconds:,.0f} records/s, {size_mb:.0f} MB input, {changed:,} events",
        "",
        f"{count:,} a side",
    )
    assert changed > count // 25
    assert peak < MEMORY_BUDGET


@pytest.fixture
def snapshot_paths(perf_db, tmp_path):
    count = data_size("snapshot_paths")
    paths = tmp_path / "paths.txt"
    with open(paths, "w", encoding="utf-8") as handle:
        for number in range(count):
            handle.write(f"/seo/page-{number}/\n")
    return count, paths


def test_in_process_snapshot(perf_db, perf_report, snapshot_paths, tmp_path, settings):
    from seo_suite.management.commands.seo_snapshot import Command

    count, paths = snapshot_paths
    output = tmp_path / "snapshot.jsonl"
    settings.SEO_SUITE = {**settings.SEO_SUITE, "CANONICAL_DOMAIN": HOST}

    def run():
        runs = 0
        with override_settings(ROOT_URLCONF="tests.adoption_urls", ALLOWED_HOSTS=[HOST]):
            while True:
                runs += 1
                command = Command()
                call_command(command, "--urls", str(paths), "--output", str(output), "--limit", str(SNAPSHOT_CHUNK),
                             stdout=io.StringIO(), stderr=io.StringIO())  # fmt: skip
                if command.exit_code != 2:
                    return runs
                assert runs <= count // SNAPSHOT_CHUNK + 2

    began = time.perf_counter()
    runs, peak = peak_memory(run)
    seconds = time.perf_counter() - began
    lines = sum(1 for _ in open(output, encoding="utf-8"))
    rate = count / seconds
    perf_report.add("seo_snapshot in-process peak memory", f"{peak / 1024 / 1024:.1f} MB", "< 150 MB", f"{count:,}")
    perf_report.add(
        "seo_snapshot in-process rate (tracing on)",
        f"{rate:,.0f} URLs/s, {seconds:.0f} s in {runs} runs of {SNAPSHOT_CHUNK:,}",
        f">= {SNAPSHOT_RATE_BUDGET:.0f}/s",
        f"{count:,}",
    )
    assert lines == count + 2  # the header, the records and the end line
    assert peak < MEMORY_BUDGET
    assert rate >= SNAPSHOT_RATE_BUDGET
