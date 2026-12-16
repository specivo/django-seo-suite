"""Performance of ``seo_check --links``: 100,000 pages with 1,000,000 links, and link extraction.

Budgets (shared hosting, 256-512 MB a process):

- 100,000 pages (10,000 small) rendered in-process in resumable chunks, ten links each:
  peak Python memory under 150 MB and about the same at both sizes (links and targets
  live in the work file), at least 50 pages a second, and every distinct target asked
  for once (the pages themselves are evaluated once and never again as link targets).
- Extraction of one page: at least 5 MB of HTML a second (failure below 2 MB/s) and
  peak memory at most three times the page size, for pages of 100 KB, 1 MB and 5 MB
  with 50, 2,000 and 10,000 links.
"""

from __future__ import annotations

import io
import json
import os
import time

import pytest
from django.core.management import call_command
from django.test import override_settings

from tests.perf import link_urls
from tests.perf.data import data_size
from tests.perf.harness import peak_memory

pytestmark = pytest.mark.perf

MEMORY_BUDGET = 150 * 1024 * 1024
PAGE_RATE_BUDGET = 50.0
EXTRACT_RATE_BUDGET = 5.0  # MB/s
EXTRACT_RATE_FAILURE = 2.0
HOST = "www.example.com"


def other_targets(count: int) -> int:
    """Distinct targets that are not pages or static files (at most /t/ 2,000, /t/gone- 50, /r/ 100),
    with the redirects' destinations."""
    found = set()
    for n in range(count):
        found.update(h for h in link_urls.links(n) if h.startswith(("/t/", "/r/")))
    found.update(f"/t/{h.split('/')[2]}/" for h in list(found) if h.startswith("/r/"))
    return len(found)


def _chunked(args: list[str], chunk: int, count: int) -> int:
    from seo_suite.management.commands.seo_check import Command

    runs = 0
    while True:
        runs += 1
        out = io.StringIO()
        call_command(Command(), *args, "--limit", str(chunk), stdout=out, stderr=io.StringIO())
        if "run the same command again" not in out.getvalue():
            return runs
        assert runs <= count // chunk + 3


def test_links_at_scale(perf_db, perf_report, tmp_path, settings, monkeypatch):
    from seo_suite.adoption.fetch import InProcessFetcher

    count = data_size("link_pages")
    link_urls.COUNT["pages"] = count
    static = tmp_path / "static"
    static.mkdir()
    for n in range(19):  # app-19.css is missing
        (static / f"app-{n}.css").write_text("body{}")
    paths = tmp_path / "paths.txt"
    with open(paths, "w", encoding="utf-8") as handle:
        handle.writelines(f"/seo/page-{n}/\n" for n in range(count))
    output, state = tmp_path / "findings.jsonl", tmp_path / "check.sqlite3"
    settings.SEO_SUITE = {**settings.SEO_SUITE, "CANONICAL_DOMAIN": HOST}
    asked = [0]
    real = InProcessFetcher.fetch_response

    def counting(self, target):
        asked[0] += 1
        return real(self, target)

    monkeypatch.setattr(InProcessFetcher, "fetch_response", counting)
    args = ["--links", "--urls-file", str(paths), "--state", str(state), "--format", "jsonl",
            "--output", str(output), "--fail-on", "never", "--select", "links"]  # fmt: skip

    def run():
        with override_settings(ROOT_URLCONF="tests.perf.link_urls", ALLOWED_HOSTS=[HOST], STATIC_URL="/static/",
                               STATIC_ROOT=str(static)):  # fmt: skip
            return _chunked(args, 5_000, count)

    began = time.perf_counter()
    runs, peak = peak_memory(run)
    seconds = time.perf_counter() - began
    rules: dict[str, int] = {}
    with open(output, encoding="utf-8") as handle:
        for line in handle:
            rule = json.loads(line)["rule"]
            rules[rule] = rules.get(rule, 0) + 1
    size = os.path.getsize(state)
    others = other_targets(count)
    links = count * 10
    perf_report.add("seo_check --links peak memory", f"{peak / 1024 / 1024:.1f} MB", "< 150 MB",
                    f"{count:,} pages, {links:,} links")  # fmt: skip
    perf_report.add(
        "seo_check --links rate (tracing on)",
        f"{count / seconds:,.0f} pages/s, {links / seconds:,.0f} links/s, {seconds:.0f} s in {runs} runs",
        f">= {PAGE_RATE_BUDGET:.0f} pages/s", f"{count:,} pages",
    )  # fmt: skip
    perf_report.add(
        "seo_check --links requests and work file",
        f"{asked[0]:,} requests ({count:,} pages + {others:,} targets), {size / 1024 / 1024:.0f} MB file,"
        f" {sum(rules.values()):,} findings",
        "each target once", f"{count:,} pages",
    )  # fmt: skip
    assert asked[0] == count + others
    assert rules.get("links.broken") == count + count // 20  # /t/gone-* from every page, app-19.css from 5 %
    assert rules.get("links.redirect") == count
    assert peak < MEMORY_BUDGET
    assert count / seconds >= PAGE_RATE_BUDGET


@pytest.mark.parametrize(("kilobytes", "links"), [(100, 50), (1_000, 2_000), (5_000, 10_000)])
def test_extraction(perf_report, kilobytes, links):
    from seo_suite.checking.linkparse import extract_links

    filler = "<p>" + "Words of a paragraph with some text in it. " * 20 + "</p>\n"
    per_link = '<p><a href="/section/page-{n}/?ref=nav">Link {n}</a> <img src="/img/{n}.jpg" alt=""></p>\n'
    parts, size, n = ["<!doctype html><html><head><title>t</title></head><body>"], 0, 0
    target = kilobytes * 1024
    every = max(1, (target // len(filler)) // max(1, links // 2))
    while size < target:
        chunk = per_link.format(n=n) if n < links // 2 and len(parts) % every == 0 else filler
        n += chunk is not filler
        parts.append(chunk)
        size += len(chunk)
    html = "".join(parts) + "</body></html>"
    rounds = 3 if kilobytes < 5_000 else 1
    began = time.perf_counter()
    for _round in range(rounds):
        found = extract_links(html, f"https://{HOST}/")
    seconds = (time.perf_counter() - began) / rounds
    _found, peak = peak_memory(lambda: extract_links(html, f"https://{HOST}/"))
    rate = len(html) / 1024 / 1024 / seconds
    perf_report.add(
        f"link extraction {kilobytes:,} KB page", f"{rate:.1f} MB/s, peak {peak / len(html):.2f} x page size",
        f">= {EXTRACT_RATE_BUDGET:.0f} MB/s, <= 3 x", f"{len(found):,} links",
    )  # fmt: skip
    assert len(found) >= links * 0.9
    assert rate >= EXTRACT_RATE_FAILURE
    assert peak <= 3 * len(html)
