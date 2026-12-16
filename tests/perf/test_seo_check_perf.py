"""Performance of ``seo_check``: resolve mode at 1,000,000 URLs, render mode at 100,000, site-wide rules at 1,000,000.

Budgets (shared hosting, 256-512 MB a process):

- Resolve mode through the command over 1,000,000 URLs (100,000 small), in
  resumable chunks (``--state``, ``--limit``): peak Python memory under 150 MB
  and about the same at both sizes. Every URL lacks a title and shares one
  (empty) description, so the run also writes a finding a URL and the
  duplicate rules see one group the size of the site.
- Render mode in-process over 100,000 paths (10,000 small), in chunks: peak
  memory under 150 MB and at least 50 URLs a second (the snapshot's budget).
- The site-wide rules' storage on their own (titles shared by two or three
  pages, a hreflang pair per page with one link back missing in 50): 1,000,000
  pages (100,000 small) in memory under 50 MB, the finish phase included.

The work file is a local SQLite file whatever the project's database is; the
resolve and render tests read and render on the database under test.
"""

from __future__ import annotations

import io
import json
import time

import pytest
from django.core.management import call_command
from django.test import override_settings

from tests.perf.data import data_size
from tests.perf.harness import peak_memory

pytestmark = pytest.mark.perf

MEMORY_BUDGET = 150 * 1024 * 1024
RULES_MEMORY_BUDGET = 50 * 1024 * 1024
RENDER_RATE_BUDGET = 50.0
HOST = "www.example.com"


def _paths_file(tmp_path, count: int):
    paths = tmp_path / "paths.txt"
    with open(paths, "w", encoding="utf-8") as handle:
        for number in range(count):
            handle.write(f"/seo/page-{number}/\n")
    return paths


def _chunked(args: list[str], chunk: int, count: int) -> int:
    """Run the command until the cycle is done; the number of runs."""
    from seo_suite.management.commands.seo_check import Command

    runs = 0
    while True:
        runs += 1
        out = io.StringIO()
        call_command(Command(), *args, "--limit", str(chunk), stdout=out, stderr=io.StringIO())
        if "run the same command again" not in out.getvalue():
            return runs
        assert runs <= count // chunk + 2


def _check(perf_report, tmp_path, settings, *, name: str, mode: str, chunk: int, label: str = "", **seo):
    count = data_size(name)
    paths = _paths_file(tmp_path, count)
    output, state = tmp_path / "findings.jsonl", tmp_path / "check.sqlite3"
    settings.SEO_SUITE = {**settings.SEO_SUITE, "CANONICAL_DOMAIN": HOST, **seo}
    label = f"{mode}{label}"
    args = ["--mode", mode, "--urls-file", str(paths), "--state", str(state), "--format", "jsonl",
            "--output", str(output), "--fail-on", "never"]  # fmt: skip

    def run():
        with override_settings(ROOT_URLCONF="tests.adoption_urls", ALLOWED_HOSTS=[HOST]):
            return _chunked(args, chunk, count)

    began = time.perf_counter()
    runs, peak = peak_memory(run)
    seconds = time.perf_counter() - began
    rules: dict[str, int] = {}
    with open(output, encoding="utf-8") as handle:
        for line in handle:
            rule = json.loads(line)["rule"]
            rules[rule] = rules.get(rule, 0) + 1
    rate = count / seconds
    findings = sum(rules.values())
    perf_report.add(f"seo_check {label} peak memory", f"{peak / 1024 / 1024:.1f} MB", "< 150 MB", f"{count:,}")
    perf_report.add(
        f"seo_check {label} rate (tracing on)",
        f"{rate:,.0f} URLs/s, {seconds:.0f} s in {runs} runs of {chunk:,}, {findings:,} findings",
        f">= {RENDER_RATE_BUDGET:.0f}/s" if mode == "render" else "",
        f"{count:,}",
    )
    assert peak < MEMORY_BUDGET
    return count, rules, rate


def test_resolve_mode(perf_db, perf_report, tmp_path, settings):
    count, rules, _rate = _check(perf_report, tmp_path, settings, name="check_urls", mode="resolve", chunk=100_000)
    assert rules.get("title.missing") == count


def test_resolve_mode_with_jsonld(perf_db, perf_report, tmp_path, settings):
    """Resolve mode with three JSON-LD blocks a page, so every ``jsonld.*`` rule runs on each URL."""
    defaults = {**settings.SEO_SUITE.get("DEFAULTS", {}), "og": {"site_name": "Example"}}
    count, rules, _rate = _check(
        perf_report, tmp_path, settings, name="check_urls", mode="resolve", chunk=100_000, label=" + jsonld",
        DEFAULT_SCHEMA_PROFILES=["WebPage", "WebSite", "Organization"], DEFAULTS=defaults,
    )  # fmt: skip
    # Recommended properties the global layer cannot fill (no object: WebPage name and url;
    # Organization logo): three infos a page, and nothing else from the profiles.
    assert rules.get("jsonld.recommended") == 3 * count
    assert not {rule for rule in rules if rule.startswith("jsonld.")} - {"jsonld.recommended"}


def test_render_mode(perf_db, perf_report, tmp_path, settings):
    count, rules, rate = _check(perf_report, tmp_path, settings, name="check_render", mode="render", chunk=5_000)
    assert sum(rules.values()) >= count  # each page lacks something (no description, a short title, ...)
    assert rate >= RENDER_RATE_BUDGET


def test_site_wide_rules(perf_report, tmp_path):
    """Duplicates and hreflang return links over every page, through the rules' own storage."""
    from seo_suite.adoption.fetch import FetchOptions
    from seo_suite.checking import Page
    from seo_suite.checking.rules.hreflang import NoReturn
    from seo_suite.checking.rules.meta import TitleDuplicate
    from seo_suite.checking.run import CheckOptions, _Runner
    from seo_suite.checking.workfile import CheckWorkFile, Pending
    from seo_suite.htmlpage import PageData

    count = data_size("check_pages")
    distinct = count * 4 // 10  # values 0..distinct-1: shared by two or three pages

    def run():
        runner = _Runner(CheckOptions(fetch=FetchOptions(host=HOST)), io.StringIO(), lambda message: None)
        runner.work = CheckWorkFile(tmp_path / "rules.sqlite3")
        runner.work.acquire(600)
        rules = (TitleDuplicate(), NoReturn())
        try:
            for start in range(0, count, 500):
                for n in range(start, min(start + 500, count)):
                    url = f"https://{HOST}/p{n}/"
                    pair = n ^ 1  # pages 2k and 2k+1 are each other's alternate
                    links = [("en", url)] if n % 100 == 1 else [("en", url), ("de", f"https://{HOST}/p{pair}/")]
                    head = PageData(titles=[f"Title {n % distinct}"], canonicals=[url], hreflang=links)
                    page = Page(url=url, path=f"/p{n}/", mode="render", status=200, head=head)
                    for rule in rules:
                        list(rule.check_page(page, runner.run))
                    runner.walked(page)
                runner.work.commit([], runner.pending, 0)
                runner.pending = Pending()
            return [sum(1 for _ in rule.finish(runner.run)) for rule in rules]
        finally:
            runner.work.close()

    began = time.perf_counter()
    (duplicates, unreturned), peak = peak_memory(run)
    seconds = time.perf_counter() - began
    perf_report.add(
        "seo_check site-wide rules peak memory", f"{peak / 1024 / 1024:.1f} MB", "< 50 MB", f"{count:,} pages"
    )
    perf_report.add(
        "seo_check site-wide rules time (tracing on)",
        f"{seconds:.0f} s, {count / seconds:,.0f} pages/s, {duplicates:,} duplicate, {unreturned:,} hreflang",
        "",
        f"{count:,} pages",
    )
    assert duplicates == count
    assert unreturned == count // 100  # page 100k+1 lists nobody, so page 100k's link is not returned
    assert peak < RULES_MEMORY_BUDGET
