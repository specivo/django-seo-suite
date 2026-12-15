"""``manage.py seo_sitemap build``: static sitemap files."""

import gzip
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from django.core.management import call_command

from seo_suite.sitemaps import build as build_module
from seo_suite.sitemaps.build import BuildError, BuildOptions, SitemapBuilder, parse_base_url
from tests.testapp.models import Article
from tests.testapp.sitemaps import ArticleSitemap

pytestmark = pytest.mark.django_db

NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
SECTIONS = {"articles": "tests.testapp.sitemaps.ArticleSitemap"}


@pytest.fixture
def sections(settings):
    settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": SECTIONS}
    ArticleSitemap.limit = 2
    yield
    del ArticleSitemap.limit


def _articles(count):
    Article.objects.bulk_create([Article(title=f"A{i}", slug=f"a{i}") for i in range(count)])


def _run(*args):
    command_args = ["seo_sitemap", "build", *map(str, args)]
    from seo_suite.management.commands.seo_sitemap import Command

    command = Command()
    call_command(command, *command_args[1:], verbosity=0)
    return command.exit_code


def _locs(path: Path):
    data = path.read_bytes()
    if path.suffix == ".gz":
        data = gzip.decompress(data)
    return [loc.text for loc in ET.fromstring(data).iterfind(".//sm:loc", NS)]


class TestBuild:
    def test_writes_index_and_pages(self, sections, tmp_path):
        _articles(5)
        assert _run("--output", tmp_path, "--base-url", "https://example.com/static/maps") == 0
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            ".seo_suite_sitemaps",  # which kind of build owns the directory
            "sitemap-articles-1.xml",
            "sitemap-articles-2.xml",
            "sitemap-articles-3.xml",
            "sitemap.xml",
        ]
        assert _locs(tmp_path / "sitemap.xml") == [
            f"https://example.com/static/maps/sitemap-articles-{n}.xml" for n in (1, 2, 3)
        ]
        pages = [_locs(tmp_path / f"sitemap-articles-{n}.xml") for n in (1, 2, 3)]
        assert sum(pages, []) == [f"https://example.com/articles/a{i}/" for i in range(5)]

    def test_gzip_pages_plain_index(self, sections, tmp_path):
        _articles(1)
        assert _run("--output", tmp_path, "--base-url", "https://example.com/", "--gzip") == 0
        assert _locs(tmp_path / "sitemap-articles-1.xml.gz") == ["https://example.com/articles/a0/"]
        assert _locs(tmp_path / "sitemap.xml") == ["https://example.com/sitemap-articles-1.xml.gz"]

    def test_dry_run_writes_nothing(self, sections, tmp_path):
        _articles(3)
        out = tmp_path / "out"
        assert _run("--output", out, "--base-url", "https://example.com/", "--dry-run") == 0
        assert not out.exists()

    def test_stale_page_files_removed(self, sections, tmp_path):
        _articles(5)
        _run("--output", tmp_path, "--base-url", "https://example.com/")
        (tmp_path / "unrelated.xml").write_text("keep")
        Article.objects.filter(slug__in=["a3", "a4"]).delete()
        assert _run("--output", tmp_path, "--base-url", "https://example.com/") == 0
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            ".seo_suite_sitemaps",  # which kind of build owns the directory
            "sitemap-articles-1.xml",
            "sitemap-articles-2.xml",
            "sitemap.xml",
            "unrelated.xml",
        ]

    def test_atomic_write_keeps_the_old_file_on_failure(self, sections, tmp_path, monkeypatch):
        _articles(1)
        _run("--output", tmp_path, "--base-url", "https://example.com/")
        before = (tmp_path / "sitemap-articles-1.xml").read_bytes()

        def failing_replace(src, dst):
            raise OSError("disk full")

        monkeypatch.setattr(build_module.os, "replace", failing_replace)
        assert _run("--output", tmp_path, "--base-url", "https://example.com/") == 1
        assert (tmp_path / "sitemap-articles-1.xml").read_bytes() == before
        assert not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp-")]

    def test_max_seconds_writes_oldest_first_and_exits_2(self, sections, tmp_path, monkeypatch):
        _articles(6)  # three pages
        clock = iter(range(1000))
        monkeypatch.setattr(build_module.time, "monotonic", lambda: next(clock))
        # Each call to the clock advances 1 s: the first page always gets written, then time is up.
        assert _run("--output", tmp_path, "--base-url", "https://example.com/", "--max-seconds", "1") == 2
        first = {p.name for p in tmp_path.glob("sitemap-articles-*.xml")}
        assert len(first) == 1
        os.utime(tmp_path / next(iter(first)), (1, 1))  # make the written file the oldest one
        assert _run("--output", tmp_path, "--base-url", "https://example.com/", "--max-seconds", "1") == 2
        second = {p.name for p in tmp_path.glob("sitemap-articles-*.xml")}
        assert len(second) == 2 and first < second
        # The index lists only the pages that exist.
        assert len(_locs(tmp_path / "sitemap.xml")) == 2

    def test_killed_run_then_rerun_completes(self, sections, tmp_path, monkeypatch):
        _articles(6)
        original = build_module.render_section_page
        calls = []

        def dies_on_second(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise KeyboardInterrupt  # the process is killed mid-run
            return original(*args, **kwargs)

        monkeypatch.setattr(build_module, "render_section_page", dies_on_second)
        with pytest.raises(KeyboardInterrupt):
            SitemapBuilder(tmp_path, "https://example.com/").run()
        assert len(list(tmp_path.glob("sitemap-articles-*.xml"))) == 1
        assert not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp-")]
        monkeypatch.setattr(build_module, "render_section_page", original)
        assert _run("--output", tmp_path, "--base-url", "https://example.com/") == 0
        assert len(_locs(tmp_path / "sitemap.xml")) == 3

    def test_overlapping_runs_are_harmless(self, sections, tmp_path, monkeypatch):
        _articles(4)
        original = build_module.render_section_page
        nested = []

        def with_second_run(*args, **kwargs):
            if not nested:
                nested.append(None)  # the second run starts while the first one renders its first page
                nested[0] = SitemapBuilder(tmp_path, "https://example.com/").run()
            return original(*args, **kwargs)

        monkeypatch.setattr(build_module, "render_section_page", with_second_run)
        result = SitemapBuilder(tmp_path, "https://example.com/").run()
        assert result.done and nested[0].done
        assert len(_locs(tmp_path / "sitemap.xml")) == 2
        assert sum((_locs(p) for p in sorted(tmp_path.glob("sitemap-articles-*.xml"))), []) == [
            f"https://example.com/articles/a{i}/" for i in range(4)
        ]

    def test_only_selected_sections(self, settings, tmp_path):
        settings.SEO_SUITE = {"SITEMAPS": {**SECTIONS, "events": "tests.testapp.sitemaps.EventSitemap"}}
        builder = SitemapBuilder(tmp_path, "https://example.com/", BuildOptions(sections=("events",)))
        assert list(builder.sitemaps) == ["events"]

    def test_partial_build_keeps_other_sections_in_the_index(self, settings, tmp_path):
        import datetime

        from tests.testapp.models import Event

        settings.SEO_SUITE = {"SITEMAPS": {**SECTIONS, "events": "tests.testapp.sitemaps.EventSitemap"}}
        Article.objects.create(
            title="A", slug="a", updated_at=datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc)
        )
        Event.objects.create(slug="e")
        assert _run("--output", tmp_path, "--base-url", "https://example.com/") == 0
        before = (tmp_path / "sitemap.xml").read_text()
        assert _run("--output", tmp_path, "--base-url", "https://example.com/", "--section", "events") == 0
        after = (tmp_path / "sitemap.xml").read_text()
        assert _locs(tmp_path / "sitemap.xml") == [
            "https://example.com/sitemap-articles-1.xml",
            "https://example.com/sitemap-events-1.xml",
        ]
        # The section not rebuilt keeps the lastmod the previous index gave it.
        assert before.split("</sitemap>")[0] == after.split("</sitemap>")[0]

    def test_section_failing_to_plan_keeps_its_files(self, sections, tmp_path, monkeypatch):
        _articles(3)
        assert _run("--output", tmp_path, "--base-url", "https://example.com/") == 0

        def broken(sitemap):
            raise RuntimeError("database down")

        monkeypatch.setattr(build_module, "section_pages", broken)
        assert _run("--output", tmp_path, "--base-url", "https://example.com/") == 1
        assert _locs(tmp_path / "sitemap.xml") == [
            "https://example.com/sitemap-articles-1.xml",
            "https://example.com/sitemap-articles-2.xml",
        ]


class TestConfigurationErrors:
    def test_no_sections_exits_1(self, tmp_path):
        assert _run("--output", tmp_path, "--base-url", "https://example.com/") == 1

    def test_unknown_section_exits_1(self, sections, tmp_path):
        assert _run("--output", tmp_path, "--base-url", "https://example.com/", "--section", "nope") == 1
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("url", ["example.com", "ftp://example.com/", "https:///x", "https://e.com/?q=1"])
    def test_bad_base_url(self, url):
        with pytest.raises(BuildError):
            parse_base_url(url)

    def test_no_base_url_without_domain_exits_1(self, sections, tmp_path, settings):
        from django.apps import apps

        if apps.is_installed("django.contrib.sites"):
            pytest.skip("the current Site gives the default base URL")
        assert _run("--output", tmp_path) == 1

    def test_default_base_url_from_canonical_domain(self, settings, tmp_path):
        settings.SEO_SUITE = {"SITEMAPS": SECTIONS, "CANONICAL_DOMAIN": "www.example.com"}
        _articles(1)
        assert _run("--output", tmp_path) == 0
        assert _locs(tmp_path / "sitemap.xml") == ["https://www.example.com/sitemap-articles-1.xml"]

    def test_usage_error_exits_1_from_the_command_line(self):
        result = subprocess.run(
            [sys.executable, "-m", "django", "seo_sitemap", "build"],
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.settings_test"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1
        assert "--output" in result.stderr
