"""Adoption tools: the page parser, records, the diff engine, readers, the external sort and the commands."""

from __future__ import annotations

import io
import json
import logging
import socket
import sys
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from seo_suite.adoption import compare, extsort, readers, records, report
from seo_suite.adoption.compare import ChangeEvent, CompareContext, diff_records, join_sorted
from seo_suite.adoption.fetch import FetchOptions, HttpFetcher, InProcessFetcher, RateLimiter, user_agent
from seo_suite.adoption.records import comparable, normalise_text, normalise_url, robots_text, url_key
from seo_suite.adoption.workfile import LeaseHeld, WorkFile
from seo_suite.htmlpage import parse_page, similarity
from tests import adoption_urls
from tests.testapp.models import Article, ProbeTick

HOST = "www.example.com"
SITEMAPS = {"articles": "tests.testapp.sitemaps.ArticleSitemap"}


def adoption_settings(**seo):
    from django.conf import settings

    return override_settings(
        ROOT_URLCONF="tests.adoption_urls",
        ALLOWED_HOSTS=[HOST],
        SEO_SUITE={**settings.SEO_SUITE, "SITEMAPS": SITEMAPS, "CANONICAL_DOMAIN": HOST, **seo},
    )


END = {"kind": "seo_snapshot_end", "schema": 1}


def read_jsonl(path: Path) -> list[dict]:
    """The header and records of a snapshot (the end line of a finished one left out: see ``ended``)."""
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if row.get("kind") != "seo_snapshot_end"]


def ended(path: Path) -> bool:
    lines = path.read_text(encoding="utf-8").splitlines()
    return bool(lines) and json.loads(lines[-1]).get("kind") == "seo_snapshot_end"


def write_jsonl(path: Path, rows: list[dict], header: dict | None = None, *, end: bool = True) -> Path:
    lines = ([header] if header else []) + rows + ([END] if header and end else [])
    path.write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
    return path


def snapshot(*args, expect_exit=0):
    command = __import__("seo_suite.management.commands.seo_snapshot", fromlist=["Command"]).Command()
    out, err = io.StringIO(), io.StringIO()
    call_command(command, *args, stdout=out, stderr=err)
    assert command.exit_code == expect_exit, out.getvalue() + err.getvalue()
    return out.getvalue()


def compare_cmd(*args):
    from seo_suite.management.commands.seo_compare import Command

    command = Command()
    out, err = io.StringIO(), io.StringIO()
    call_command(command, *args, stdout=out, stderr=err)
    return command.exit_code, out.getvalue(), err.getvalue()


# ======================================================================================
# The page parser
# ======================================================================================
PAGE = """<html><head><title> Shoes &amp; boots </title>
<meta name="description" content="  Fine   shoes ">
<meta name="keywords" content="shoes">
<meta name="ROBOTS" content="noindex, follow">
<meta name="googlebot" content="nofollow"><meta name="Bingbot" content="noarchive">
<link rel="canonical" href="/shoes/"><link rel="canonical" href="/other/">
<link rel="alternate" hreflang="DE" href="/de/schuhe/">
<meta property="og:title" content="OG"><meta property="og:image" content="/a.png">
<meta property="og:image" content="/b.png">
<meta name="twitter:card" content="summary">
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"Product","name":"x"},
{"@type":["FAQPage"]}]}</script>
<script type="application/ld+json">{not json</script>
</head><body><header>Site header words</header><nav><ul><li>Home<li>Shop</ul></nav>
<svg><title>Icon</title></svg><h1>Big <b>shoes</b></h1><p>Main text about shoes and boots.</p>
<a href="/x/">x</a><a href="https://www.example.com/y/">y</a><a href="https://other.example/">o</a>
<a href="mailto:a@b">m</a><a href="#top">t</a><footer>Footer words</footer></body></html>"""


class TestParsePage:
    def test_head_tags(self):
        page = parse_page(PAGE, "https://www.example.com/shoes/")
        assert page.titles == ["Shoes & boots"]  # the SVG title is not a page title
        assert page.description == "Fine shoes"
        assert page.keywords == ["shoes"]
        assert page.robots == ["noindex, follow"]
        assert page.bot_robots == {"googlebot": ["nofollow"], "bingbot": ["noarchive"]}
        assert page.canonicals == ["/shoes/", "/other/"]
        assert page.hreflang == [("de", "/de/schuhe/")]
        assert page.og == {"og:title": ["OG"], "og:image": ["/a.png", "/b.png"]}
        assert page.twitter == {"twitter:card": ["summary"]}
        assert page.h1 == "Big shoes"

    def test_jsonld_blocks_items_and_rich_results(self):
        page = parse_page(PAGE)
        valid, broken = page.jsonld
        assert valid.types == ("FAQPage", "Product") and valid.valid
        assert {(i.type, i.rich, i.retired) for i in valid.items} == {
            ("Product", True, False),
            ("FAQPage", False, True),
        }
        assert not broken.valid and broken.types == () and len(broken.hash) == 64

    def test_jsonld_hash_ignores_formatting(self):
        a = parse_page('<script type="application/ld+json">{"a": 1, "@type": "Event"}</script>')
        b = parse_page('<script type="application/ld+json">{"@type":"Event",\n "a":1}</script>')
        assert a.jsonld[0].hash == b.jsonld[0].hash

    def test_main_content_skips_boilerplate(self):
        page = parse_page(PAGE, "https://www.example.com/shoes/")
        # "big shoes main text about shoes and boots x y o m t": header, nav, footer, svg left out
        assert page.content.words == 13

    def test_main_element_wins(self):
        page = parse_page("<body><p>outside words</p><div role='main'><div>inside</div> too</div><p>after</p></body>")
        assert page.content.words == 2

    def test_unclosed_items_in_nav_do_not_hide_the_page(self):
        page = parse_page("<body><nav><ul><li>a<li>b</ul></nav><p>one two three</p></body>")
        assert page.content.words == 3

    def test_internal_links(self):
        assert parse_page(PAGE, "https://www.example.com/shoes/").internal_links == 2
        assert parse_page(PAGE).internal_links == 1  # without the page URL only relative links count

    def test_simhash_tells_a_typo_from_a_rewrite(self):
        text = " ".join(f"word{i}" for i in range(200))
        typo = text.replace("word100", "wrod100")
        rewrite = " ".join(f"other{i}" for i in range(200))
        base = parse_page(f"<p>{text}</p>").content.simhash
        assert similarity(base, parse_page(f"<p>{typo}</p>").content.simhash) > 0.85
        assert similarity(base, parse_page(f"<p>{rewrite}</p>").content.simhash) < 0.75
        assert similarity(None, base) is None and similarity("zz", base) is None

    @pytest.mark.parametrize("html", ["", "not html", "<title>", "<<<>>>", "<script>", "\x00\x01", "<h1><h1>x"])
    def test_never_raises(self, html):
        page = parse_page(html)
        assert page.content is not None

    def test_record_from_html_has_the_schema_version(self):
        record = records.record_from_html("https://example.com/", "<title>T</title>")
        assert record["schema"] == records.RECORD_VERSION and record["title"] == "T"


# ======================================================================================
# Records and normalisation
# ======================================================================================
class TestNormalisation:
    def test_text(self):
        assert normalise_text("  Tom &amp;\n Jerry  ") == "Tom & Jerry"
        assert normalise_text("Café") == "Café"
        assert normalise_text(None) == ""

    @pytest.mark.parametrize("value", ["NOINDEX,Follow", "noindex", " noindex , index ,follow", "noindex, noindex"])
    def test_robots_equivalent_forms(self, value):
        assert robots_text(value) == "noindex"

    def test_robots_none_is_both(self):
        assert robots_text("none") == "noindex, nofollow"
        assert robots_text("index, follow") == "" == robots_text("all")

    def test_robots_header_scope(self):
        assert records.split_robots_header("googlebot: noindex") == ("googlebot", " noindex")
        assert records.split_robots_header("noindex, nofollow") == (None, "noindex, nofollow")
        assert records.split_robots_header("unavailable_after: 2030-01-01") == (None, "unavailable_after: 2030-01-01")

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("HTTPS://WWW.Example.COM:443/a/b/?q=1#frag", "https://www.example.com/a/b?q=1"),
            ("http://example.com:8080/", "http://example.com:8080/"),
            ("/caf%c3%a9/", "/caf%C3%A9"),
            ("/café", "/caf%C3%A9"),
            ("/%7euser/", "/~user"),
            ("/a b", "/a%20b"),
        ],
    )
    def test_urls(self, url, expected):
        assert normalise_url(url) == expected

    def test_relative_urls_resolve_against_the_page(self):
        assert normalise_url("../b/", "https://example.com/a/c/") == "https://example.com/a/b"
        assert normalise_url("") is None and normalise_url(None) is None
        assert normalise_url("http://[bad/") is not None  # a malformed host is compared as text

    def test_keys(self):
        assert url_key("https://Example.com/a/") == "/a" == url_key("/a")
        assert url_key("https://example.com/a/", match_host=True) == "example.com/a"
        assert url_key("/a/", keep_slash=True) == "/a/"

    def test_heuristic_pattern(self):
        assert records.heuristic_pattern("/blog/2024/05/my-post/") == "/blog/{n}/{n}/*/"
        assert records.heuristic_pattern("/item/3f2a9c1e-77aa/") == "/item/{id}/"
        assert records.heuristic_pattern("/") == "/"

    @pytest.mark.parametrize(
        "hostile",
        [
            {"url": "/x", "robots": "noindex", "hreflang": "oops", "jsonld": ["x", 1], "og": [1], "bot_robots": "x"},
            {"url": "/x", "jsonld_items": "x", "content": "x", "status": [200], "link": "x", "titles": "2"},
            {"url": "/x", "hreflang": [["en"], [1, 2, 3], ["en", "/e"]], "x_robots_tag": 5},
        ],
    )
    def test_comparable_survives_hostile_records(self, hostile):
        out = comparable(hostile)
        assert out["key"] == "/x"


# ======================================================================================
# The diff engine
# ======================================================================================
def rec(**fields) -> dict:
    raw = {
        "url": "https://www.example.com/a/",
        "status": 200,
        "title": "T",
        "description": "D",
        "h1": "H",
        "robots": [],
        "x_robots_tag": [],
        "canonical": None,
        "in_sitemap": True,
    }
    raw.update(fields)
    return comparable(raw)


def kinds(before, after, ctx=None) -> set[tuple[str, str, str]]:
    return {(e.field, e.kind, e.severity) for e in diff_records(before, after, ctx)}


class TestDiffEngine:
    def test_no_difference(self):
        assert diff_records(rec(), rec()) == []

    def test_events_are_structured(self):
        (event,) = diff_records(rec(title="Old"), rec(title="New"))
        assert event == ChangeEvent("https://www.example.com/a/", "title", "changed", "warning", "Old", "New", "")
        assert event.as_dict()["severity"] == "warning"

    def test_status_change_is_critical_and_hides_content_diffs(self):
        assert kinds(rec(), rec(status=404, title="Not found")) == {("status", "changed", "critical")}

    def test_failed_fetch_is_a_status_change(self):
        (event,) = diff_records(rec(), rec(status=None, error="TimeoutError"))
        assert event.severity == "critical" and "TimeoutError" in event.after

    def test_redirect_target(self):
        before = rec(status=301, location="/x/")
        assert kinds(before, rec(status=301, location="/y/")) == {("location", "changed", "critical")}
        assert kinds(before, rec(status=301, location="https://www.example.com/x")) == set()

    @pytest.mark.parametrize(
        "after",
        [{"robots": ["noindex"]}, {"robots": ["NONE"]}, {"x_robots_tag": ["noindex"]}],
    )
    def test_noindex_added_is_critical(self, after):
        assert ("robots", "noindex_added", "critical") in kinds(rec(), rec(**after))

    def test_bot_specific_noindex(self):
        found = kinds(rec(), rec(bot_robots={"googlebot": ["noindex"]}))
        assert found == {("robots:googlebot", "noindex_added", "critical")}
        found = kinds(rec(), rec(x_robots_tag=["bingbot: nofollow"]))
        assert found == {("robots:bingbot", "nofollow_added", "critical")}

    def test_generic_change_is_reported_once(self):
        before = rec(bot_robots={"googlebot": ["noarchive"]})
        assert kinds(before, rec(robots=["noindex"], bot_robots={"googlebot": ["noarchive"]})) == {
            ("robots", "noindex_added", "critical")
        }

    def test_noindex_removed_is_a_warning(self):
        assert kinds(rec(robots=["noindex, nofollow"]), rec()) == {
            ("robots", "noindex_removed", "warning"),
            ("robots", "nofollow_removed", "warning"),
        }

    def test_other_robots_tokens_are_info(self):
        assert kinds(rec(robots=["max-snippet:50"]), rec()) == {("robots", "changed", "info")}

    def test_canonical_moved(self):
        assert kinds(rec(canonical="/a/"), rec(canonical="/b/")) == {("canonical", "moved", "critical")}
        # absent means the page itself
        assert kinds(rec(), rec(canonical="https://www.example.com/elsewhere/")) == {("canonical", "moved", "critical")}

    def test_canonical_tag_removed_without_moving_is_info(self):
        assert kinds(rec(canonical="https://www.example.com/a/"), rec()) == {("canonical", "removed", "info")}
        assert kinds(rec(canonical="/a"), rec(canonical="https://www.example.com/a/")) == set()

    def test_left_the_sitemap(self):
        assert kinds(rec(), rec(in_sitemap=False)) == {("in_sitemap", "removed", "critical")}
        assert kinds(rec(in_sitemap=False), rec()) == {("in_sitemap", "added", "info")}
        assert kinds(rec(), rec(in_sitemap=None)) == set()

    def test_robots_txt_block(self):
        ctx = CompareContext("User-agent: *\nDisallow:\n", "User-agent: *\nDisallow: /a/\n")
        assert ("robots_txt", "blocked", "critical") in kinds(rec(), rec(), ctx)
        ctx = CompareContext(None, "User-agent: Googlebot\nDisallow: /a\n")  # a crawl export: allowed before
        (event,) = diff_records(rec(), rec(), ctx)
        assert event.after == "disallowed for Googlebot"
        assert kinds(rec(), rec(), CompareContext("x", "x")) == set()

    def test_urls_on_one_side_are_not_diffed(self):
        ctx = CompareContext("", "User-agent: *\nDisallow: /a/\n")
        assert diff_records(rec(), None, ctx) == [] == diff_records(None, rec(), ctx)
        assert compare.missing_event(rec(), None).severity == "warning"
        assert compare.missing_event(None, rec()).severity == "info"

    def test_a_sitemap_change_does_not_hide_content_changes(self):
        found = kinds(rec(in_sitemap=False), rec(in_sitemap=True, robots=["noindex"], title="New"))
        assert found == {
            ("in_sitemap", "added", "info"),
            ("robots", "noindex_added", "critical"),
            ("title", "changed", "warning"),
        }

    def test_rich_result_lost_is_critical(self):
        product = [{"type": "Product", "hash": "1", "rich": True, "retired": False}]
        faq = [{"type": "FAQPage", "hash": "2", "rich": False, "retired": True}]
        assert ("rich_result", "lost", "critical") in kinds(rec(jsonld_items=product), rec(jsonld_items=[]))
        assert ("rich_result_retired", "lost", "info") in kinds(rec(jsonld_items=faq), rec(jsonld_items=[]))
        assert ("rich_result", "gained", "info") in kinds(rec(jsonld_items=[]), rec(jsonld_items=product))

    def test_warning_and_info_fields(self):
        found = kinds(
            rec(hreflang=[["en", "/en/"]], og={"og:title": ["A"]}, keywords="k", twitter={"twitter:card": ["x"]}),
            rec(hreflang=[], og={"og:title": ["B"]}, keywords="", twitter={}),
        )
        assert found == {
            ("hreflang", "removed", "warning"),
            ("og:title", "changed", "warning"),
            ("keywords", "removed", "info"),
            ("twitter:card", "removed", "info"),
        }

    def test_content_rewritten_or_edited(self):
        text = " ".join(f"w{i}" for i in range(300))
        edited = parse_page(f"<p>{text.replace('w5 ', 'w5x ')}</p>").content
        rewritten = parse_page("<p>" + " ".join(f"z{i}" for i in range(300)) + "</p>").content
        original = parse_page(f"<p>{text}</p>").content
        as_dict = lambda c: {"words": c.words, "hash": c.hash, "simhash": c.simhash}  # noqa: E731
        assert ("content", "edited", "info") in kinds(rec(content=as_dict(original)), rec(content=as_dict(edited)))
        assert ("content", "rewritten", "warning") in kinds(
            rec(content=as_dict(original)), rec(content=as_dict(rewritten))
        )

    def test_internal_links_threshold(self):
        assert kinds(rec(internal_links=10), rec(internal_links=12)) == set()
        assert kinds(rec(internal_links=10), rec(internal_links=30)) == {("internal_links", "changed", "info")}

    def test_unknown_fields_are_not_compared(self):
        before = comparable({"url": "/a/", "status": 200, "title": "T"})  # a crawl export without description
        assert diff_records(before, rec(title="T", description="new")) == []

    def test_pattern_from_record_or_context(self):
        (event,) = diff_records(rec(title="A", pattern="/p/<slug>/"), rec(title="B"))
        assert event.pattern == "/p/<slug>/"
        (event,) = diff_records(rec(title="A"), rec(title="B"), CompareContext(pattern_of=lambda url: "guess"))
        assert event.pattern == "guess"


def sorted_lines(*records_) -> list[str]:
    rows = []
    for r in records_:
        c = comparable(r)
        rows.append(f"{c['key']}\0{c['exact']}\t{json.dumps(c)}\n")
    return sorted(rows, key=extsort.line_key)


class TestJoin:
    def test_trailing_slash_variants_pair_exactly_first(self):
        before = sorted_lines({"url": "/a", "status": 301}, {"url": "/a/", "status": 200})
        after = sorted_lines({"url": "/a/", "status": 200}, {"url": "/a", "status": 404})
        pairs = [(b["exact"], a["exact"], b["status"], a["status"]) for b, a in join_sorted(iter(before), iter(after))]
        assert sorted(pairs) == [("/a", "/a", 301, 404), ("/a/", "/a/", 200, 200)]

    def test_slash_only_difference_pairs(self):
        pairs = list(join_sorted(iter(sorted_lines({"url": "/a/"})), iter(sorted_lines({"url": "/a"}))))
        assert len(pairs) == 1 and None not in pairs[0]

    def test_one_sided_and_duplicates(self):
        before = sorted_lines({"url": "/a", "title": "1"}, {"url": "/a", "title": "2"}, {"url": "/b"})
        pairs = list(join_sorted(iter(before), iter(sorted_lines({"url": "/c"}))))
        assert [(b and b["url"], a and a["url"]) for b, a in pairs] == [("/a", None), ("/b", None), (None, "/c")]
        assert pairs[0][0]["title"] == "2"  # the last record of a repeated URL wins


# ======================================================================================
# External sort
# ======================================================================================
class TestExternalSort:
    def test_many_chunks_and_merge_passes(self, tmp_path):
        import random

        rng = random.Random(3)
        keys = [f"/{rng.randrange(10_000):05d}" for _ in range(5_000)]
        with extsort.ExternalSorter(tmp_path, chunk_bytes=1024, fan_in=3) as sorter:
            for number, key in enumerate(keys):
                sorter.add(key, str(number))
            assert len(sorter._chunks) > 9
            lines = list(sorter.lines())
        got = [line.rstrip("\n").split("\t") for line in lines]
        assert [k for k, _ in got] == sorted(keys)
        # stable: equal keys keep the order they were added in
        for key in set(keys):
            numbers = [int(n) for k, n in got if k == key]
            assert numbers == sorted(numbers)
        assert not any(tmp_path.iterdir())  # temporary files removed

    def test_to_file_can_be_read_twice(self, tmp_path):
        with extsort.ExternalSorter(tmp_path, chunk_bytes=1024) as sorter:
            for key in ("b", "a", "c") * 200:
                sorter.add(key, "x")
            path = sorter.to_file()
            first = list(extsort.ExternalSorter.read_file(path))
            assert first == list(extsort.ExternalSorter.read_file(path)) and len(first) == 600


# ======================================================================================
# Readers
# ======================================================================================
SF_HEADER = (
    '"Address","Content","Status Code","Status","Indexability","Title 1","Title 1 Length","Title 1 Pixel Width",'
    '"Title 2","Meta Description 1","Meta Description Length 1","Meta Keyword 1","h1 – 1","h1 – Len-1",'
    '"Meta Robots 1","Meta Robots 2","X-Robots-Tag 1","Canonical Link Element 1","Redirect URI","Redirect Type"'
)


class TestReaders:
    def test_screaming_frog_export(self, tmp_path):
        path = tmp_path / "internal_html.csv"
        path.write_bytes(
            (
                "﻿"
                + SF_HEADER
                + "\r\n"
                + '"https://www.example.com/a/","text/html; charset=utf-8","200","OK","Indexable","Title A","7","60",'
                '"Second","Desc A","6","kw","Heading A","9","noindex","nofollow","googlebot: noarchive",'
                '"https://www.example.com/a/","",""\r\n'
                '"https://www.example.com/old/","text/html","301","Moved","Non-Indexable","","","","","","","","",'
                '"","","","","","https://www.example.com/new/","HTTP Redirect"\r\n'
            ).encode()
        )
        with readers.open_records(path) as reader:
            assert reader.format == "screaming-frog"
            first, second = list(reader)
        assert first["url"] == "https://www.example.com/a/" and first["status"] == 200
        assert first["title"] == "Title A" and first["titles"] == 2
        assert first["description"] == "Desc A" and first["keywords"] == "kw" and first["h1"] == "Heading A"
        assert first["robots"] == ["noindex", "nofollow"] and first["x_robots_tag"] == ["googlebot: noarchive"]
        assert first["canonical"] == "https://www.example.com/a/" and first["canonicals"] == 1
        assert "location" not in first and first["content_type"].startswith("text/html")
        assert second["status"] == 301 and second["location"] == "https://www.example.com/new/"

    def test_title_line_above_the_header(self, tmp_path):
        path = tmp_path / "old.csv"
        path.write_text('"Internal - HTML"\n"Address","Status Code","Title 1"\n"/a","200","T"\n', encoding="utf-8")
        with readers.open_records(path, input_format="screaming-frog") as reader:
            assert list(reader) == [{"url": "/a", "status": 200, "title": "T", "titles": 1}]

    def test_generic_csv_and_column_map(self, tmp_path):
        path = tmp_path / "other.csv"
        path.write_text(
            "Link,Page Title,status,robots,in_sitemap,hreflang,og:title\n/a,T,200,noindex,yes,en /en/; de /de/,OG\n",
            encoding="utf-8",
        )
        with readers.open_records(path, columns="url=Link,title=Page Title") as reader:
            (record,) = list(reader)
        assert record == {
            "url": "/a",
            "title": "T",
            "status": 200,
            "robots": ["noindex"],
            "in_sitemap": True,
            "hreflang": [["en", "/en/"], ["de", "/de/"]],
            "og": {"og:title": ["OG"]},
        }

    def test_column_map_errors(self, tmp_path):
        with pytest.raises(readers.InputError):
            readers.parse_columns("title")
        with pytest.raises(readers.InputError):
            readers.parse_columns("password=Secret")
        path = tmp_path / "nourl.csv"
        path.write_text("a,b\n1,2\n", encoding="utf-8")
        with pytest.raises(readers.InputError), readers.open_records(path) as reader:
            list(reader)

    def test_csv_caps(self, tmp_path, monkeypatch):
        import csv

        limit = csv.field_size_limit()
        path = tmp_path / "big.csv"
        path.write_text("url,title\n/a," + "x" * 5000 + "\n", encoding="utf-8")
        with pytest.raises(readers.InputError), readers.open_records(path, max_field_chars=1000) as reader:
            list(reader)
        assert csv.field_size_limit() == limit  # restored
        with pytest.raises(readers.InputError), readers.open_records(path, max_line_bytes=1000) as reader:
            list(reader)
        monkeypatch.setattr(readers, "MAX_COLUMNS", 3)
        path.write_text("url,a,b,c\n/a,1,2,3\n", encoding="utf-8")
        with pytest.raises(readers.InputError), readers.open_records(path) as reader:
            list(reader)

    def test_a_row_over_many_quoted_lines_is_capped(self, tmp_path):
        path = tmp_path / "multi.csv"
        path.write_text('url,title\n/a,"' + "x\n" * 2000 + '"\n', encoding="utf-8")
        with (
            pytest.raises(readers.InputError, match="row near line"),
            readers.open_records(path, max_line_bytes=1000) as reader,
        ):
            list(reader)

    def test_snapshot_skips_bad_lines(self, tmp_path):
        path = tmp_path / "s.jsonl"
        path.write_text(
            '{"kind": "seo_snapshot", "robots_txt": ""}\n{"url": "/a"}\nnot json\n[1]\n{"no": "url"}\n'
            + '{"url": "/b", "x": "'
            + "y" * 3000
            + '"}\n'
            + "[" * 50_000
            + "\n"
            + '{"url": "/c"}\n',
            encoding="utf-8",
        )
        with readers.open_records(path, max_line_bytes=2000) as reader:
            urls = [r["url"] for r in reader]
            assert reader.header == {"kind": "seo_snapshot", "robots_txt": ""}
            assert reader.skipped == 5
        assert urls == ["/a", "/c"]


# ======================================================================================
# Report and outputs
# ======================================================================================
class TestReport:
    @pytest.mark.parametrize("value", ["=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx", " =1", "\n=1", "\uff1dSUM(1)"])
    def test_formula_injection_neutralised(self, value):
        assert report.neutralise(value) == "'" + value

    def test_plain_values_unchanged(self):
        assert report.neutralise("Title") == "Title" and report.neutralise(None) == "" and report.neutralise(3) == "3"

    def test_uniform_group_is_one_fix(self):
        summary = report.Summary()
        for number in range(25):
            summary.add([ChangeEvent(f"/p/{number}/", "description", "removed", "warning", "Buy", "", "/p/<slug>/")])
        summary.add([ChangeEvent("/q/", "title", "changed", "warning", "a", "b", "/q/")])
        assert summary.uniform_groups() == {("description", "removed", "/p/<slug>/")}
        text = report.render_text(summary)
        assert "25  /p/<slug>/: description removed" in text and "fix the template or default once" in text
        assert summary.at_least("warning") and not summary.at_least("critical")

    def test_varied_group_is_not_uniform(self):
        summary = report.Summary()
        for number in range(25):
            summary.add([ChangeEvent(f"/p/{number}/", "title", "changed", "warning", f"T{number}", "x", "/p/")])
        assert summary.uniform_groups() == set()

    def test_untrusted_names_cannot_grow_the_groups(self, monkeypatch):
        monkeypatch.setattr(report, "MAX_GROUPS", 2)
        summary = report.Summary()
        for number in range(100):
            summary.add([ChangeEvent("/u", f"og:x{number}", "changed", "info", "a" * 10_000, "b", f"/p{number}/")])
        assert len(summary.groups) == 3
        assert all(len(e.before) <= report.MAX_KEPT_CHARS for g in summary.groups.values() for e in g.examples)

    def test_terminal_escapes_are_not_printed(self):
        summary = report.Summary()
        summary.add([ChangeEvent("/u\x1b[2J", "og:\x1b]0;x\x07", "changed", "warning", "\x1b[31m", "b", "/p\x1b/")])
        assert "\x1b" not in report.render_text(summary)

    def test_group_cap(self, monkeypatch):
        monkeypatch.setattr(report, "MAX_GROUPS", 2)
        summary = report.Summary()
        for number in range(5):
            summary.add([ChangeEvent("/u", "title", "changed", "warning", "a", "b", f"/p{number}/")])
        assert len(summary.groups) == 3 and summary.totals["warning"] == 5

    @pytest.mark.parametrize("fmt", ["csv", "json", "jsonl"])
    def test_writers(self, fmt):
        handle = io.StringIO()
        writer = report.EventWriter(handle, fmt)
        writer.write(ChangeEvent("/a", "title", "changed", "warning", "=cmd()", "@x", "/p/"))
        writer.write(ChangeEvent("/b", "status", "changed", "critical", 200, 404, ""))
        writer.close()
        text = handle.getvalue()
        if fmt == "json":
            assert [e["url"] for e in json.loads(text)] == ["/a", "/b"]
        elif fmt == "jsonl":
            assert [json.loads(line)["url"] for line in text.splitlines()] == ["/a", "/b"]
        else:
            assert "'=cmd()" in text and "'@x" in text and text.startswith("severity,url,pattern")

    def test_empty_json_array(self):
        handle = io.StringIO()
        writer = report.EventWriter(handle, "json")
        writer.close()
        assert json.loads(handle.getvalue()) == []


# ======================================================================================
# seo_snapshot in-process
# ======================================================================================
@pytest.fixture
def site(db):
    Article.objects.create(title="First", slug="first")
    Article.objects.create(title="Second", slug="second")
    adoption_urls.COMMITTED.clear()
    with adoption_settings():
        yield


def url_file(tmp_path, *paths) -> Path:
    path = tmp_path / "urls.txt"
    path.write_text("# a comment\n\n" + "\n".join(paths) + "\n", encoding="utf-8")
    return path


ALL_PATHS = ("/", "/writes/", "/noindex/", "/redirect/", "/offsite/", "/boom/", "/stream/", "/missing/", "/ua/")


@pytest.mark.django_db
class TestSnapshotInProcess:
    def test_records(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        snapshot("--sitemaps", "--urls", str(url_file(tmp_path, *ALL_PATHS)), "--output", str(out))
        header, *rows = read_jsonl(out)
        assert header["kind"] == "seo_snapshot" and header["schema"] == 1 and header["mode"] == "inprocess"
        assert header["robots_txt"] == "User-agent: *\nDisallow: /private/\n"
        by_path = {r["url"].replace(f"https://{HOST}", ""): r for r in rows}
        assert by_path["/articles/first/"]["title"] == "First" and by_path["/articles/first/"]["in_sitemap"] is True
        assert by_path["/articles/first/"]["pattern"] == "/articles/<slug:slug>/"
        assert by_path["/articles/first/"]["object"] == f"testapp.article:{Article.objects.get(slug='first').pk}"
        assert by_path["/"]["in_sitemap"] is False and by_path["/"]["section"] is None
        assert by_path["/noindex/"]["robots"] == ["noindex"]
        assert by_path["/noindex/"]["x_robots_tag"] == ["googlebot: nofollow"]
        assert by_path["/redirect/"]["status"] == 301 and by_path["/redirect/"]["location"] == "/articles/first/"
        assert by_path["/offsite/"]["location"] == "https://elsewhere.example/landing/"  # recorded, not followed
        assert by_path["/boom/"]["status"] == 500
        assert by_path["/missing/"]["status"] == 404
        assert by_path["/stream/"]["title"] == "Streamed"
        assert by_path["/ua/"]["title"] == user_agent()
        assert all(r["schema"] == 1 for r in rows)

    def test_get_side_effects_are_rolled_back(self, site, tmp_path):
        from django.core import mail

        sent = len(mail.outbox)
        snapshot("--urls", str(url_file(tmp_path, "/writes/")), "--output", str(tmp_path / "s.jsonl"))
        assert ProbeTick.objects.count() == 0
        assert adoption_urls.COMMITTED == []
        assert len(mail.outbox) == sent  # the run's own in-memory outbox, not the test's

    def test_a_found_500_is_not_logged_to_the_admins(self, site, tmp_path, caplog):
        with caplog.at_level(logging.ERROR, logger="django.request"):
            snapshot("--urls", str(url_file(tmp_path, "/boom/")), "--output", str(tmp_path / "s.jsonl"))
        assert not [r for r in caplog.records if r.name == "django.request"]
        assert logging.getLogger("django.request").filters == []  # the filter is removed after the run

    def _environs(self, fetcher):
        seen = []
        original = fetcher.handler

        def spy(environ, start_response):
            seen.append(dict(environ))
            return original(environ, start_response)

        fetcher.handler = spy
        return seen

    def test_requests_carry_the_check_marker(self, site, tmp_path):
        fetcher = InProcessFetcher(FetchOptions(host=HOST))
        seen = self._environs(fetcher)
        with override_settings(ROOT_URLCONF="tests.adoption_urls"), fetcher:
            fetcher.fetch("/")
        [environ] = seen
        assert environ["SEO_SUITE_CHECK"] == "1" and environ["wsgi.url_scheme"] == "https"
        assert environ["HTTP_HOST"] == HOST and environ["HTTP_USER_AGENT"].startswith("django-seo-suite-snapshot/")

    def test_cookies_are_not_carried_between_urls(self, site):
        fetcher = InProcessFetcher(FetchOptions(host=HOST))
        seen = self._environs(fetcher)
        with override_settings(ROOT_URLCONF="tests.adoption_urls"), fetcher:
            fetcher.fetch("/")
            fetcher.fetch("/articles/first/")
        assert [environ.get("HTTP_COOKIE", "") for environ in seen] == ["", ""]

    def test_memory_does_not_grow_with_the_url_count(self, site, tmp_path):
        """``django.test.Client`` leaves a ``weakref.finalize`` per request for the life of the process."""
        import gc
        import weakref

        urls = tmp_path / "urls.txt"
        urls.write_text("".join(f"/seo/page-{n}/\n" for n in range(600)), encoding="utf-8")
        gc.collect()
        before = len(weakref.finalize._registry)
        snapshot("--urls", str(urls), "--output", str(tmp_path / "s.jsonl"))
        gc.collect()
        assert len(weakref.finalize._registry) - before < 50  # the test client left 2 a request: 1,200

    def test_closing_a_response_does_not_close_the_connection(self, site, tmp_path, monkeypatch):
        """``request_finished`` runs ``close_old_connections``, which would end the rollback transaction
        on a file or server database (in-memory SQLite ignores ``close()``, so it is spied on here)."""
        from django.db.backends.base.base import BaseDatabaseWrapper

        inside = []
        real = BaseDatabaseWrapper.close_if_unusable_or_obsolete

        def spy(self):
            inside.append(self.in_atomic_block)
            return real(self)

        monkeypatch.setattr(BaseDatabaseWrapper, "close_if_unusable_or_obsolete", spy)
        for cap in ("5000000", "100"):  # a capped stream is closed before it ends
            out = tmp_path / f"s{cap}.jsonl"
            snapshot(
                "--urls", str(url_file(tmp_path, "/", "/stream/", "/boom/")), "--output", str(out), "--max-bytes", cap
            )
        assert True not in inside

    def test_a_closed_connection_stops_the_run(self, site, tmp_path):
        from django.db import connection

        try:
            with pytest.raises(CommandError, match="closed the database connection"):
                snapshot("--urls", str(url_file(tmp_path, "/close/")), "--output", str(tmp_path / "s.jsonl"))
        finally:
            connection.closed_in_transaction = False

    def test_body_cap(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        snapshot("--urls", str(url_file(tmp_path, "/stream/")), "--output", str(out), "--max-bytes", "60")
        row = read_jsonl(out)[1]
        assert row["truncated"] is True

    def test_resume_in_chunks(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        args = ("--sitemaps", "--urls", str(url_file(tmp_path, *ALL_PATHS)), "--output", str(out))
        assert "Run again" in snapshot(*args, "--limit", "4", expect_exit=2)
        snapshot(*args, "--limit", "4", expect_exit=2)
        assert "complete" in snapshot(*args)
        header, *rows = read_jsonl(out)
        assert len(rows) == 11 and len({r["url"] for r in rows}) == 11
        assert "already" not in snapshot(*args)  # a finished snapshot stays finished
        assert len(read_jsonl(out)) == 12

    def test_a_finished_snapshot_ends_with_one_end_line(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        args = ("--urls", str(url_file(tmp_path, "/", "/noindex/")), "--output", str(out))
        snapshot(*args, "--limit", "1", expect_exit=2)
        assert not ended(out)
        snapshot(*args)
        snapshot(*args)
        lines = out.read_text(encoding="utf-8").splitlines()
        assert ended(out) and sum('"seo_snapshot_end"' in line for line in lines) == 1
        assert json.loads(lines[-1])["records"] == 2

    def test_skipped_hosts_are_counted_across_slices(self, site, tmp_path):
        urls = tmp_path / "urls.txt"
        urls.write_text(f"https://{HOST}/a/\nhttps://other.example/b/\n", encoding="utf-8")
        text = snapshot("--urls", str(urls), "--output", str(tmp_path / "s"), "--base-url", f"https://{HOST}",
                        "--dry-run")  # fmt: skip
        assert "1 URLs on other hosts skipped" in text

    def test_a_killed_batch_is_cut_off(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        args = ("--urls", str(url_file(tmp_path, "/", "/noindex/", "/missing/")), "--output", str(out))
        snapshot(*args, "--limit", "1", expect_exit=2)
        with open(out, "ab") as handle:
            handle.write(b'{"url": "half-written')  # a run killed while appending
        snapshot(*args)
        rows = read_jsonl(out)
        assert len(rows) == 4

    def test_max_seconds_stops_with_exit_2(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        snapshot(
            "--urls", str(url_file(tmp_path, *ALL_PATHS)), "--output", str(out), "--max-seconds", "0", expect_exit=2
        )

    def test_a_second_copy_does_nothing(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        work = WorkFile(Path(f"{out}.state"))
        work.acquire(600)
        try:
            text = snapshot("--urls", str(url_file(tmp_path, "/")), "--output", str(out))
        finally:
            work.close()
        assert "Another seo_snapshot run" in text and not out.exists()
        other = WorkFile(Path(f"{out}.state"))
        with pytest.raises(LeaseHeld):
            other.acquire(600)
        other.close()

    def test_a_file_that_is_no_database_leaves_no_open_connection(self, tmp_path, monkeypatch):
        import sqlite3

        from seo_suite.adoption import workfile

        opened = []
        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            opened.append(real_connect(*args, **kwargs))
            return opened[-1]

        monkeypatch.setattr(workfile.sqlite3, "connect", connect)
        state = tmp_path / "text.state"
        state.write_text("not a database " * 100, encoding="utf-8")
        with pytest.raises(sqlite3.DatabaseError):
            WorkFile(state)
        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            opened[0].execute("SELECT 1")

    def test_an_existing_file_is_not_overwritten(self, site, tmp_path):
        out = tmp_path / "before.jsonl"
        out.write_text("precious\n", encoding="utf-8")
        with pytest.raises(CommandError, match="--restart"):
            snapshot("--urls", str(url_file(tmp_path, "/")), "--output", str(out))
        assert out.read_text(encoding="utf-8") == "precious\n"
        snapshot("--urls", str(url_file(tmp_path, "/")), "--output", str(out), "--restart")
        assert len(read_jsonl(out)) == 2

    def test_restart_waits_for_the_lease(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        snapshot("--urls", str(url_file(tmp_path, "/")), "--output", str(out))
        work = WorkFile(Path(f"{out}.state"))
        work.acquire(600)
        try:
            text = snapshot("--urls", str(url_file(tmp_path, "/")), "--output", str(out), "--restart")
        finally:
            work.close()
        assert "Another seo_snapshot run" in text and len(read_jsonl(out)) == 2

    def test_a_run_that_lost_its_lease_commits_nothing(self, site, tmp_path, monkeypatch):
        out = tmp_path / "s.jsonl"
        real = WorkFile.next_batch

        def taken_over(self, size):
            self.db.execute("UPDATE lease SET holder = 'other copy'")  # while this run fetches
            return real(self, size)

        monkeypatch.setattr(WorkFile, "next_batch", taken_over)
        text = snapshot("--urls", str(url_file(tmp_path, "/", "/noindex/")), "--output", str(out))
        assert "Another seo_snapshot run" in text
        work = WorkFile(Path(f"{out}.state"))
        try:  # the batch was written but never committed: the next run cuts it off
            assert work.get("committed_offset") == len(out.read_bytes().splitlines(keepends=True)[0])
            assert work.counts()[0] == 0
        finally:
            work.close()

    def test_other_options_are_refused_until_restart(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        snapshot("--urls", str(url_file(tmp_path, "/")), "--output", str(out))
        with pytest.raises(CommandError, match="--restart"):
            snapshot("--urls", str(url_file(tmp_path, "/")), "--output", str(out), "--sample", "3")
        snapshot(
            "--urls", str(url_file(tmp_path, "/", "/noindex/")), "--output", str(out), "--sample", "3", "--restart"
        )
        assert len(read_jsonl(out)) == 3

    def test_samples_are_stable(self, site, tmp_path):
        for number in range(20):
            Article.objects.create(title=f"A{number}", slug=f"a{number}")
        results = []
        for run in range(2):
            out = tmp_path / f"s{run}.jsonl"
            snapshot("--sitemaps", "--urls", str(url_file(tmp_path, *ALL_PATHS)), "--output", str(out), "--sample", "5")
            results.append(sorted(r["url"] for r in read_jsonl(out)[1:]))
        assert results[0] == results[1] and len(results[0]) == 5

    def test_sample_per_pattern(self, site, tmp_path):
        for number in range(20):
            Article.objects.create(title=f"A{number}", slug=f"a{number}")
        out = tmp_path / "s.jsonl"
        snapshot("--sitemaps", "--urls", str(url_file(tmp_path, *ALL_PATHS)), "--output", str(out),
                 "--sample-per-pattern", "2")  # fmt: skip
        patterns = [r["pattern"] for r in read_jsonl(out)[1:]]
        assert patterns.count("/articles/<slug:slug>/") == 2
        assert len(patterns) == 2 + len(ALL_PATHS)  # every other path is its own pattern

    def test_dry_run_writes_nothing(self, site, tmp_path):
        out = tmp_path / "s.jsonl"
        text = snapshot("--sitemaps", "--output", str(out), "--dry-run")
        assert "Would snapshot 2 of 2 URLs" in text
        assert not out.exists() and not Path(f"{out}.state").exists()

    def test_dry_run_eta_over_http(self, site, tmp_path):
        text = snapshot("--sitemaps", "--output", str(tmp_path / "s"), "--dry-run", "--base-url", f"https://{HOST}")
        assert "time at the set rate: 0m 1s" in text

    def test_hidden_sitemaps_only_when_asked(self, db, tmp_path):
        Article.objects.create(title="Secret", slug="secret")
        hidden = {"SITEMAP_HIDDEN": {"secret_path": "k7f3q9x2m4p8r1t6w3z5", "sections": ["articles"]}}
        with adoption_settings(**hidden):
            text = snapshot("--sitemaps", "--output", str(tmp_path / "a"), "--dry-run")
            assert "Would snapshot 0 of 0" in text
            text = snapshot("--sitemaps", "--include-hidden", "--output", str(tmp_path / "b"), "--dry-run")
            assert "Would snapshot 1 of 1" in text

    def test_urls_from_a_crawl_export_and_a_snapshot(self, site, tmp_path):
        export = tmp_path / "crawl.csv"
        export.write_text('"Address","Status Code"\n"https://www.example.com/noindex/","200"\n', encoding="utf-8")
        first = tmp_path / "first.jsonl"
        snapshot("--urls", str(export), "--output", str(first))
        second = tmp_path / "second.jsonl"
        snapshot("--urls", str(first), "--output", str(second))
        assert [r["url"] for r in read_jsonl(second)[1:]] == [f"https://{HOST}/noindex/"]

    def test_usage_errors(self, site, tmp_path):
        with pytest.raises(CommandError, match="--sitemaps"):
            snapshot("--output", str(tmp_path / "s"))
        with pytest.raises(CommandError, match="no such file"):
            snapshot("--urls", str(tmp_path / "nope.txt"), "--output", str(tmp_path / "s"))
        with pytest.raises(CommandError, match="base-url"):
            snapshot("--sitemaps", "--output", str(tmp_path / "s"), "--base-url", "ftp://x")
        with pytest.raises(CommandError, match="credentials"):
            snapshot("--sitemaps", "--output", str(tmp_path / "s"), "--base-url", "https://u:p@x.example")

    def test_usage_error_exit_code_is_1(self, tmp_path):
        import subprocess

        result = subprocess.run(
            [sys.executable, "-m", "django", "seo_snapshot", "--output", str(tmp_path / "s"), "--limit", "0"],
            capture_output=True,
            env={**__import__("os").environ, "DJANGO_SETTINGS_MODULE": "tests.settings_test"},
            check=False,
        )
        assert result.returncode == 1


# ======================================================================================
# HTTP mode: never touches the network in tests
# ======================================================================================
@pytest.fixture
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


class FakeResponse:
    def __init__(self, status=200, body=b"<title>T</title>", headers=None):
        self.status = status
        self.body = body
        self.headers = Message()
        for name, value in (headers or {"Content-Type": "text/html; charset=utf-8"}).items():
            self.headers[name] = value
        self.closed = False

    def getcode(self):
        return self.status

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]

    def close(self):
        self.closed = True


class FakeOpener:
    def __init__(self, responses=None):
        self.requests = []
        self.responses = responses or {}

    def open(self, request, timeout=None):
        self.requests.append((request.full_url, dict(request.header_items()), timeout))
        response = self.responses.get(request.full_url, FakeResponse())
        if isinstance(response, Exception):
            raise response
        return response


def http_fetcher(opener, **options):
    return HttpFetcher(f"https://{HOST}", FetchOptions(rate=1000, **options), opener=opener)


class TestHttpFetcher:
    def test_fetches_only_the_base_host(self, no_network):
        opener = FakeOpener()
        fetcher = http_fetcher(opener, timeout=3)
        record = fetcher.fetch("/a/")
        assert record["title"] == "T" and record["status"] == 200
        url, headers, timeout = opener.requests[0]
        assert url == f"https://{HOST}/a/" and headers["User-agent"] == user_agent() and timeout == 3
        for target in ("//evil.example/x", "evil", "@evil.example/"):
            assert fetcher.fetch(target)["error"].startswith("refused")
        assert len(opener.requests) == 1

    def test_redirects_are_not_followed(self, no_network):
        error = urllib.error.HTTPError(f"https://{HOST}/r/", 301, "Moved", Message(), io.BytesIO(b""))
        error.headers["Location"] = "https://elsewhere.example/"
        record = http_fetcher(FakeOpener({f"https://{HOST}/r/": error})).fetch("/r/")
        assert record["status"] == 301 and record["location"] == "https://elsewhere.example/"

    def test_real_opener_does_not_follow(self, no_network):
        from seo_suite.adoption.fetch import _NoRedirect, build_opener

        assert any(isinstance(h, _NoRedirect) for h in build_opener().handlers)
        assert _NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example/") is None

    def test_dot_segments_are_refused(self, no_network):
        opener = FakeOpener()
        fetcher = HttpFetcher(f"https://{HOST}/shop", FetchOptions(rate=1000), opener=opener)
        for target in ("/../admin/", "/a/%2e%2e/b", "/./x"):
            assert fetcher.fetch(target)["error"].startswith("refused")
        assert opener.requests == []

    def test_environment_proxies_are_ignored(self, monkeypatch):
        from seo_suite.adoption.fetch import build_opener

        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")

        def proxies(opener):
            return [h.proxies for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]

        assert proxies(build_opener()) == []  # an empty ProxyHandler replaces the default one
        assert proxies(build_opener(use_env_proxy=True))[0]["https"] == "http://proxy.invalid:3128"

    def test_errors_become_failed_records(self, no_network):
        opener = FakeOpener({f"https://{HOST}/t/": TimeoutError("timed out")})
        record = http_fetcher(opener).fetch("/t/")
        assert record["status"] is None and "TimeoutError" in record["error"]

    def test_response_cap(self, no_network):
        opener = FakeOpener({f"https://{HOST}/big/": FakeResponse(body=b"<title>Big</title>" + b"x" * 500)})
        record = http_fetcher(opener, max_bytes=100).fetch("/big/")
        assert record["truncated"] is True and record["title"] == "Big"

    def test_concurrency(self, no_network):
        opener = FakeOpener()
        records_ = http_fetcher(opener, concurrency=3).fetch_many([f"/{n}/" for n in range(9)])
        assert [r["url"] for r in records_] == [f"https://{HOST}/{n}/" for n in range(9)]

    def test_rate_limiter_spaces_requests(self, monkeypatch):
        slept = []
        clock = [100.0]
        monkeypatch.setattr("seo_suite.adoption.fetch.time.monotonic", lambda: clock[0])
        monkeypatch.setattr("seo_suite.adoption.fetch.time.sleep", slept.append)
        limiter = RateLimiter(2.0)
        for _ in range(3):
            limiter.wait()
        assert slept == [0.5, 1.0]

    def test_snapshot_over_http_skips_other_hosts(self, site, tmp_path, no_network, monkeypatch):
        opener = FakeOpener()
        monkeypatch.setattr("seo_suite.adoption.fetch.build_opener", lambda **kwargs: opener)
        urls = tmp_path / "urls.txt"
        urls.write_text(f"https://{HOST}/a/\nhttps://elsewhere.example/b/\n/c/\n", encoding="utf-8")
        out = tmp_path / "s.jsonl"
        text = snapshot("--urls", str(urls), "--output", str(out), "--base-url", f"https://{HOST}", "--rate", "1000")
        assert "1 URLs on other hosts skipped" in text
        requested = [url for url, _h, _t in opener.requests]
        assert requested == [f"https://{HOST}/robots.txt", f"https://{HOST}/a/", f"https://{HOST}/c/"]
        assert read_jsonl(out)[0]["mode"] == "http"


# ======================================================================================
# seo_compare
# ======================================================================================
def snap(tmp_path, name, rows, robots_txt="") -> Path:
    header = {"kind": "seo_snapshot", "schema": 1, "robots_txt": robots_txt}
    base = {"status": 200, "title": "T", "description": "D", "robots": [], "canonical": None, "in_sitemap": True}
    return write_jsonl(tmp_path / name, [{**base, **row} for row in rows], header)


class TestCompareCommand:
    def test_no_differences(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/"}])
        code, out, _err = compare_cmd(str(before), str(before))
        assert code == 0 and "No differences." in out

    def test_critical_exits_1(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/"}, {"url": "/b/"}])
        after = snap(tmp_path, "a.jsonl", [{"url": "/a/", "robots": ["noindex"]}, {"url": "/b/", "title": "New"}])
        code, out, _err = compare_cmd(str(before), str(after))
        assert code == 1
        assert "CRITICAL" in out and "robots noindex added" in out and "WARNING" in out

    def test_fail_on(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/"}])
        after = snap(tmp_path, "a.jsonl", [{"url": "/a/", "title": "New"}])
        assert compare_cmd(str(before), str(after))[0] == 0
        assert compare_cmd(str(before), str(after), "--fail-on", "warning")[0] == 1
        assert compare_cmd(str(before), str(after), "--fail-on", "never")[0] == 0

    def test_csv_output_is_formula_safe(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/", "title": '=HYPERLINK("x")'}])
        after = snap(tmp_path, "a.jsonl", [{"url": "/a/", "title": "+cmd"}])
        output = tmp_path / "out.csv"
        compare_cmd(str(before), str(after), "--format", "csv", "--output", str(output))
        text = output.read_text(encoding="utf-8")
        assert "'=HYPERLINK" in text and "'+cmd" in text

    def test_json_to_stdout(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/"}])
        after = snap(tmp_path, "a.jsonl", [{"url": "/a/", "status": 404}])
        code, out, err = compare_cmd(str(before), str(after), "--format", "json")
        assert code == 1 and json.loads(out)[0]["field"] == "status" and "Compared 1 URLs" in err

    def test_missing_urls(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/"}, {"url": "/gone/"}])
        after = snap(tmp_path, "a.jsonl", [{"url": "/a/"}, {"url": "/new/"}])
        _code, out, _err = compare_cmd(str(before), str(after))
        assert "not in the after side" in out and "only in the after side" in out
        _code, out, _err = compare_cmd(str(before), str(after), "--ignore-missing")
        assert "No differences." in out

    def test_robots_txt_from_headers(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/"}])
        after = snap(tmp_path, "a.jsonl", [{"url": "/a/"}], robots_txt="User-agent: *\nDisallow: /a\n")
        code, out, _err = compare_cmd(str(before), str(after))
        assert code == 1 and "now blocked by robots.txt" in out

    def test_screaming_frog_before(self, tmp_path):
        export = tmp_path / "internal_html.csv"
        export.write_text(
            '"Address","Status Code","Title 1","Meta Description 1","Meta Robots 1","Canonical Link Element 1"\n'
            '"https://www.example.com/a/","200","T","D","","https://www.example.com/a/"\n',
            encoding="utf-8",
        )
        after = snap(tmp_path, "a.jsonl", [{"url": f"https://{HOST}/a", "canonical": f"https://{HOST}/b/"}])
        code, out, _err = compare_cmd(str(export), str(after))
        assert code == 1 and "canonical moved" in out and "screaming-frog" in out

    def test_an_empty_or_unfinished_side_cannot_pass_the_gate(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/"}])
        empty = write_jsonl(tmp_path / "empty.jsonl", [], {"kind": "seo_snapshot", "schema": 1})
        unfinished = write_jsonl(tmp_path / "half.jsonl", [{"url": "/a/"}], {"kind": "seo_snapshot"}, end=False)
        for after, message in ((empty, "no records"), (unfinished, "unfinished snapshot")):
            with pytest.raises(CommandError, match=message) as raised:
                compare_cmd(str(before), str(after))
            assert raised.value.returncode == 2
        assert compare_cmd(str(before), str(unfinished), "--allow-incomplete")[0] == 0

    def test_ignore_missing_also_ignores_robots_txt_for_them(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/"}, {"url": "/gone/"}])
        after = snap(tmp_path, "a.jsonl", [{"url": "/a/"}], robots_txt="User-agent: *\nDisallow: /gone/\n")
        code, out, _err = compare_cmd(str(before), str(after), "--ignore-missing")
        assert code == 0 and "No differences." in out

    def test_missing_urls_are_warnings(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": "/a/"}, {"url": "/gone/"}])
        after = snap(tmp_path, "a.jsonl", [{"url": "/a/"}])
        assert compare_cmd(str(before), str(after), "--fail-on", "warning")[0] == 1

    def test_unreadable_input_exits_2(self, tmp_path):
        bad = tmp_path / "bad.csv"
        bad.write_text("a,b\n1,2\n", encoding="utf-8")
        with pytest.raises(CommandError) as raised:
            compare_cmd(str(bad), str(bad))
        assert raised.value.returncode == 2
        with pytest.raises(CommandError) as raised:
            compare_cmd(str(tmp_path / "none"), str(bad))
        assert raised.value.returncode == 2

    def test_end_to_end_with_the_project(self, site, tmp_path):
        paths = url_file(tmp_path, "/", "/noindex/")
        before = tmp_path / "before.jsonl"
        snapshot("--sitemaps", "--urls", str(paths), "--output", str(before))
        Article.objects.filter(slug="second").update(title="Renamed")
        Article.objects.filter(slug="first").delete()
        after = tmp_path / "after.jsonl"
        snapshot("--sitemaps", "--urls", str(before), "--output", str(after))
        code, out, _err = compare_cmd(str(before), str(after))
        assert code == 1
        assert "/articles/<slug:slug>/: status changed" in out
        assert "/articles/<slug:slug>/: title changed" in out


class TestCompareModule:
    def test_public_names(self):
        assert set(compare.__all__) >= {"ChangeEvent", "diff_records", "join_sorted"}
        assert compare.severity_rank("critical") < compare.severity_rank("info")


# ======================================================================================
# Installing the version changes nothing until a command runs
# ======================================================================================
def test_requests_never_load_the_adoption_code(tmp_path):
    """No middleware, signal or setting: serving pages does not even import the adoption modules."""
    import os
    import subprocess

    script = tmp_path / "serve.py"
    script.write_text(
        "import sys, django\n"
        "django.setup()\n"
        "from django.test.utils import setup_test_environment\n"
        "setup_test_environment()\n"
        "from django.test import Client\n"
        "from django.test.utils import override_settings\n"
        "with override_settings(ALLOWED_HOSTS=['testserver'], ROOT_URLCONF='tests.adoption_urls'):\n"
        "    from django.db import connection\n"
        "    connection.creation.create_test_db(verbosity=0)\n"
        "    client = Client()\n"
        "    assert client.get('/').status_code == 200\n"
        "    assert client.get('/missing/').status_code == 404\n"
        "loaded = sorted(m for m in sys.modules if m.startswith(('seo_suite.adoption', 'seo_suite.htmlpage')))\n"
        "print(loaded)\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        env={  # its own in-memory database: a server's test database belongs to this run
            **{k: v for k, v in os.environ.items() if k != "SEO_SUITE_TEST_DATABASE_URL"},
            "DJANGO_SETTINGS_MODULE": "tests.settings_test",
            "PYTHONPATH": str(root),
        },
        cwd=root,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip() == "[]"
