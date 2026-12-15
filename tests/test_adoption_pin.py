"""seo_pin: pinning the "before" values as path and object rules (needs the seopath/seoobject apps)."""

from __future__ import annotations

import io
import json

import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

if not apps.is_installed("seo_suite.contrib.seopath"):
    pytest.skip("seo_suite.contrib.seopath is not installed", allow_module_level=True)

from seo_suite.adoption import pin as pin_module  # noqa: E402
from seo_suite.adoption.pin import pin_digest  # noqa: E402
from seo_suite.contrib.seoobject.models import SeoObject  # noqa: E402
from seo_suite.contrib.seopath.models import SeoPath  # noqa: E402
from tests.testapp.models import Article  # noqa: E402

pytestmark = pytest.mark.django_db

HOST = "www.example.com"
HEADER = {"kind": "seo_snapshot", "schema": 1, "robots_txt": ""}
BASE = {"status": 200, "title": "T", "description": "D", "robots": [], "canonical": None, "in_sitemap": True}


def snap(tmp_path, name, rows) -> str:
    path = tmp_path / name
    lines = [HEADER] + [{**BASE, **row} for row in rows] + [{"kind": "seo_snapshot_end", "schema": 1}]
    path.write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
    return str(path)


def pin(*args):
    from seo_suite.management.commands.seo_pin import Command

    command = Command()
    out = io.StringIO()
    call_command(command, *args, stdout=out, stderr=io.StringIO())
    return command.exit_code, out.getvalue()


def url(path):
    return f"https://{HOST}{path}"


@pytest.fixture
def changed(tmp_path):
    before = snap(
        tmp_path,
        "before.jsonl",
        [
            {"url": url("/a/"), "title": "Old A", "description": "Old D"},
            {"url": url("/b/"), "robots": [], "canonical": url("/b/")},
            {"url": url("/c/"), "title": "Same"},
            {"url": url("/q/?page=2"), "title": "Query"},
            {"url": url("/gone/"), "title": "Gone"},
        ],
    )
    after = snap(
        tmp_path,
        "after.jsonl",
        [
            {"url": url("/a/"), "title": "New A", "description": "New D"},
            {"url": url("/b/"), "robots": ["noindex"], "canonical": url("/elsewhere/")},
            {"url": url("/c/"), "title": "Same"},
            {"url": url("/q/?page=2"), "title": "Changed"},
            {"url": url("/gone/"), "status": 404},
        ],
    )
    return before, after


def rule(path):
    return SeoPath.objects.get(path=path)


class TestPinPaths:
    def test_dry_run_is_the_default(self, changed):
        code, out = pin(*changed)
        assert code == 0 and "Would create 2 rules" in out and "Dry run" in out
        assert "Skipped 1: URL has a query string." in out
        assert not SeoPath.objects.exists()

    def test_apply_writes_marked_rules_for_changed_fields_only(self, changed):
        code, out = pin(*changed, "--apply")
        assert code == 0 and "Created 2 rules" in out
        a, b = rule("/a/"), rule("/b/")
        assert (a.title, a.description, a.robots, a.canonical) == ("Old A", "Old D", "", "")
        assert b.title == "" and b.robots == "index,follow" and b.canonical == url("/b/")  # as the page wrote it
        assert a.pin_digest == pin_digest(pin_module._row_values(a)) and b.pin_digest
        assert not SeoPath.objects.filter(path__in=["/c/", "/gone/", "/q/"]).exists()

    def test_idempotent(self, changed):
        pin(*changed, "--apply")
        code, out = pin(*changed, "--apply")
        assert "Created 0 rules, updated 0; 2 already pinned" in out
        assert SeoPath.objects.count() == 2

    def test_a_rule_written_by_a_person_is_never_changed(self, changed):
        SeoPath.objects.create(path="/a/", title="Mine")
        _code, out = pin(*changed, "--apply")
        assert "kept 1 written by a person" in out
        assert rule("/a/").title == "Mine" and rule("/a/").pin_digest == ""

    def test_an_edited_pinned_rule_is_left_alone(self, changed):
        pin(*changed, "--apply")
        SeoPath.objects.filter(path="/a/").update(title="Edited in the shell")
        _code, out = pin(*changed, "--apply")
        assert "1 edited since" in out and rule("/a/").title == "Edited in the shell"

    def test_new_values_merge_into_an_unedited_pin(self, tmp_path, changed):
        pin(*changed, "--apply")
        before = snap(tmp_path, "b2.jsonl", [{"url": url("/a/"), "title": "Old A", "keywords": "k", "h1": "x"}])
        after = snap(tmp_path, "a2.jsonl", [{"url": url("/a/"), "title": "Old A", "description": "Changed again"}])
        pin(before, after, "--apply")
        a = rule("/a/")
        assert (a.title, a.description) == ("Old A", "D")
        assert a.pin_digest == pin_digest(pin_module._row_values(a))

    def test_pattern_wide_change_is_not_pinned_per_url(self, tmp_path):
        rows = [{"url": url(f"/p/{n}/"), "description": "Shop now", "pattern": "/p/<slug>/"} for n in range(25)]
        before = snap(tmp_path, "b.jsonl", rows)
        after = snap(tmp_path, "a.jsonl", [{**r, "description": ""} for r in rows])
        _code, out = pin(before, after, "--apply")
        assert "25 changes are the same for a whole URL pattern" in out and not SeoPath.objects.exists()
        pin(before, after, "--apply", "--include-patterns")
        assert SeoPath.objects.count() == 25

    def test_unstorable_values_are_skipped(self, tmp_path):
        before = snap(
            tmp_path,
            "b.jsonl",
            [{"url": url("/long/"), "title": "x" * 300}, {"url": url("/bad/"), "robots": ["max-snippet:abc"]}],
        )
        after = snap(tmp_path, "a.jsonl", [{"url": url("/long/"), "title": "y"}, {"url": url("/bad/")}])
        _code, out = pin(before, after, "--apply")
        assert "Skipped 1: title value not storable." in out and "Skipped 1: robots value not storable." in out
        assert not SeoPath.objects.exists()

    def test_a_persons_rule_for_all_sites_or_languages_is_not_outranked(self, changed):
        SeoPath.objects.create(path="/a/", title="Mine for every site and language")
        _code, out = pin(*changed, "--apply", "--site-id", "3", "--language", "de")
        assert "kept 1 written by a person" in out
        assert not SeoPath.objects.filter(path="/a/", site_scope=3).exists()

    def test_canonical_rules(self, tmp_path):
        before = snap(
            tmp_path,
            "b.jsonl",
            [
                {"url": url("/none/"), "canonical": None},
                {"url": url("/away/"), "canonical": "https://evil.example/x/"},
                {"url": url("/rel/"), "canonical": "/rel/?a=1"},
            ],
        )
        after = snap(
            tmp_path, "a.jsonl", [{"url": url(p), "canonical": url("/other/")} for p in ("/none/", "/away/", "/rel/")]
        )
        _code, out = pin(before, after, "--apply")
        assert "Skipped 1: no canonical tag before." in out and "Skipped 1: canonical on another host." in out
        assert list(SeoPath.objects.values_list("path", "canonical")) == [("/rel/", url("/rel/?a=1"))]

    def test_object_label_from_an_imported_before_file_is_ignored(self, tmp_path, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "OBJECT_MODELS": ["testapp.article"]}
        before = snap(tmp_path, "b.jsonl", [{"url": url("/x/"), "title": "Old", "object": "testapp.article:1"}])
        after = snap(tmp_path, "a.jsonl", [{"url": url("/x/"), "title": "New"}])
        pin(before, after, "--apply")
        assert rule("/x/").title == "Old"

    def test_control_characters_in_paths_are_skipped(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": url("/a%1B[2J/"), "title": "Old"}])
        after = snap(tmp_path, "a.jsonl", [{"url": url("/a%1B[2J/"), "title": "New"}])
        _code, out = pin(before, after, "--apply")
        assert "path too long or not printable" in out and not SeoPath.objects.exists()

    def test_a_rule_saved_meanwhile_is_not_overwritten_or_removed(self, changed, monkeypatch):
        pin(*changed, "--apply")
        row = rule("/a/")
        stale = pin_module._delete_unchanged
        SeoPath.objects.filter(pk=row.pk).update(title="Mine now", pin_digest="")  # an admin save
        assert stale(SeoPath, [row]) == 0 and rule("/a/").title == "Mine now"

    def test_site_and_language(self, changed):
        pin(*changed, "--apply", "--site-id", "3", "--language", "de")
        assert set(SeoPath.objects.values_list("site_id", "site_scope", "language")) == {(3, 3, "de")}

    def test_max_seconds_stops_with_exit_2(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pin_module, "BATCH", 2)
        rows = [{"url": url(f"/m{n}/"), "title": f"Old {n}"} for n in range(6)]
        before = snap(tmp_path, "b.jsonl", rows)
        after = snap(tmp_path, "a.jsonl", [{**r, "title": f"New {n}"} for n, r in enumerate(rows)])
        code, out = pin(before, after, "--apply", "--max-seconds", "0")
        assert code == 2 and "Stopped by --max-seconds" in out and SeoPath.objects.count() == 2
        code, _out = pin(before, after, "--apply")
        assert code == 0 and SeoPath.objects.count() == 6

    def test_a_concurrent_copy_is_harmless(self, changed, monkeypatch):
        original = SeoPath.objects.bulk_create

        def race(rows, **kwargs):
            from seo_suite.sites import get_current_site_id

            SeoPath.objects.create(
                path="/a/", site_id=get_current_site_id(None), title="Old A", description="Old D", pin_digest="x" * 64
            )
            return original(rows, **kwargs)

        monkeypatch.setattr(SeoPath.objects, "bulk_create", race)
        code, out = pin(*changed, "--apply")
        assert code == 0 and SeoPath.objects.count() == 2

    def test_list_and_remove(self, changed):
        assert "No rules were written by seo_pin." in pin("--list")[1]
        pin(*changed, "--apply")
        SeoPath.objects.create(path="/mine/", title="Mine")
        assert "2 pinned" in pin("--list")[1]
        SeoPath.objects.filter(path="/b/").update(robots="noarchive")  # edited since: kept
        assert "Would delete 1 pinned rules; kept 1 edited since." in pin("--remove")[1]
        assert SeoPath.objects.count() == 3
        pin("--remove", "--apply")
        assert set(SeoPath.objects.values_list("path", flat=True)) == {"/b/", "/mine/"}

    def test_robots_from_the_header_are_pinned_as_the_page_had_them(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": url("/h/"), "x_robots_tag": ["noindex"]}])
        after = snap(tmp_path, "a.jsonl", [{"url": url("/h/"), "x_robots_tag": []}])
        pin(before, after, "--apply")
        assert rule("/h/").robots == "noindex"

    def test_a_uniform_change_does_not_hide_other_kinds(self, tmp_path):
        rows = [{"url": url(f"/p/{n}/"), "title": "Shop", "pattern": "/p/<slug>/"} for n in range(25)]
        rows.append({"url": url("/p/odd/"), "title": "Odd", "pattern": "/p/<slug>/"})
        after = [{**r, "title": "Shop | Example"} for r in rows[:25]] + [{**rows[25], "title": ""}]
        pin(snap(tmp_path, "b.jsonl", rows), snap(tmp_path, "a.jsonl", after), "--apply")
        # the uniform "changed" group is one fix; the lone "removed" title is still pinned
        assert list(SeoPath.objects.values_list("path", "title")) == [("/p/odd/", "Odd")]

    def test_a_real_insert_error_is_not_counted_as_pinned(self, changed, monkeypatch):
        from django.db import IntegrityError

        def broken(rows, **kwargs):
            raise IntegrityError("check constraint failed")

        monkeypatch.setattr(SeoPath.objects, "bulk_create", broken)
        monkeypatch.setattr(SeoPath, "save", lambda self, **kwargs: broken([]))
        with pytest.raises(IntegrityError):
            pin(*changed, "--apply")

    @pytest.mark.parametrize(
        "args", [("--site-id", "0"), ("--site-id", "-2"), ("--language", "x" * 11), ("--language", "en;drop")]
    )
    def test_scope_options_are_checked(self, changed, args):
        with pytest.raises(CommandError):
            pin(*changed, *args)

    def test_list_and_remove_take_no_files(self, changed):
        with pytest.raises(CommandError, match="no BEFORE/AFTER"):
            pin(*changed, "--remove")

    def test_list_by_scope(self, changed):
        pin(*changed, "--apply", "--site-id", "3")
        assert "2 pinned" in pin("--list")[1] and "0 pinned" in pin("--list", "--site-id", "4")[1]

    def test_usage(self, changed):
        with pytest.raises(CommandError):
            pin()
        with pytest.raises(CommandError):
            pin(*changed, "--apply", "--dry-run")


class TestPinnedValuesRender:
    def test_pinned_values_are_escaped(self, tmp_path):
        evil = "</title><script>alert(1)</script>"
        before = snap(tmp_path, "b.jsonl", [{"url": url("/seo/x/"), "title": evil, "description": '"><img src=x>'}])
        after = snap(tmp_path, "a.jsonl", [{"url": url("/seo/x/"), "title": "Fine", "description": "Fine"}])
        pin(before, after, "--apply")
        with override_settings(ROOT_URLCONF="tests.adoption_urls", ALLOWED_HOSTS=[HOST]):
            from django.test import Client

            html = Client(HTTP_HOST=HOST).get("/seo/x/").content.decode()
        assert "<script>alert(1)</script>" not in html and "&lt;/title&gt;&lt;script&gt;" in html
        assert "<img src=x>" not in html

    def test_marker_changes_no_response(self, client):
        """Install changes nothing: a rule renders the same with or without the mark, with the same queries."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        row = SeoPath.objects.create(path="/seo/y/", title="Kept")
        with override_settings(ROOT_URLCONF="tests.adoption_urls", ALLOWED_HOSTS=["testserver"]):
            client.get("/seo/y/")  # warms the per-process caches (current site)
            with CaptureQueriesContext(connection) as plain:
                first = client.get("/seo/y/").content
            SeoPath.objects.filter(pk=row.pk).update(pin_digest="a" * 64)
            with CaptureQueriesContext(connection) as marked:
                second = client.get("/seo/y/").content
        assert first == second and len(plain) == len(marked)


class TestAdmin:
    def test_saving_a_pinned_rule_in_the_admin_takes_it_over(self, admin_client):
        row = SeoPath.objects.create(path="/a/", title="Pinned", pin_digest="a" * 64)
        page = f"/admin/seo_suite_seopath/seopath/{row.pk}/change/"
        data = {"path": "/a/", "site_id": "", "language": "", "title": "Mine now", "description": "",
                "keywords": "", "canonical": "", "og_image": "", "extra_jsonld": "[]"}  # fmt: skip
        with override_settings(ROOT_URLCONF="tests.urls"):
            response = admin_client.post(page, data)
            assert response.status_code == 302, response.content[:2000]
            row.refresh_from_db()
            assert row.title == "Mine now" and row.pin_digest == ""
            listing = admin_client.get("/admin/seo_suite_seopath/seopath/?pinned=yes")
        assert listing.status_code == 200 and b"0 SEO path rules" in listing.content


@pytest.mark.skipif(not apps.is_installed("seo_suite.contrib.seoobject"), reason="needs seoobject")
class TestPinObjects:
    def test_allowlisted_sitemap_objects_get_object_rules(self, tmp_path, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "OBJECT_MODELS": ["testapp.article"]}
        article = Article.objects.create(title="A", slug="a")
        label = f"testapp.article:{article.pk}"
        before = snap(tmp_path, "b.jsonl", [{"url": url("/articles/a/"), "title": "Old", "object": label}])
        after = snap(tmp_path, "a.jsonl", [{"url": url("/articles/a/"), "title": "New", "object": label}])
        _code, out = pin(before, after, "--apply")
        row = SeoObject.objects.get()
        assert (row.object_id, row.title, row.content_type.model) == (article.pk, "Old", "article")
        assert row.pin_digest and not SeoPath.objects.exists()

    def test_objects_not_allowlisted_get_path_rules(self, tmp_path):
        before = snap(tmp_path, "b.jsonl", [{"url": url("/x/"), "title": "Old", "object": "testapp.article:1"}])
        after = snap(tmp_path, "a.jsonl", [{"url": url("/x/"), "title": "New"}])
        pin(before, after, "--apply")
        assert rule("/x/").title == "Old" and not SeoObject.objects.exists()


@pytest.mark.skipif(not apps.is_installed("seo_suite.contrib.redirects"), reason="needs the redirects app")
class TestSnapshotLeavesRedirectData:
    def test_hit_counts_are_not_touched(self, tmp_path, settings):
        from seo_suite.contrib.redirects import hits
        from seo_suite.contrib.redirects.models import Redirect

        hits.reset()
        settings.SEO_SUITE = {**settings.SEO_SUITE, "REDIRECTS_TRACK_HITS": True, "CANONICAL_DOMAIN": HOST}
        redirect = Redirect.objects.create(source="/old-page/", target="/")
        urls = tmp_path / "urls.txt"
        urls.write_text("/old-page/\n", encoding="utf-8")
        out = tmp_path / "s.jsonl"
        with override_settings(ROOT_URLCONF="tests.adoption_urls", ALLOWED_HOSTS=[HOST]):
            call_command("seo_snapshot", "--urls", str(urls), "--output", str(out), stdout=io.StringIO(),
                         stderr=io.StringIO())  # fmt: skip
        row = json.loads(out.read_text().splitlines()[1])
        assert row["status"] == 301
        redirect.refresh_from_db()
        assert redirect.hits == 0 and hits._pending == {}
        hits.reset()

    @pytest.mark.django_db(transaction=True)
    def test_404s_are_not_logged(self, tmp_path, settings):
        """The 404 log skips the snapshot's requests: nothing written, nothing remembered for later."""
        from seo_suite.contrib.redirects import notfound
        from seo_suite.contrib.redirects.models import NotFoundPath

        notfound.reset()
        settings.SEO_SUITE = {**settings.SEO_SUITE, "NOT_FOUND_LOG": True}
        urls = tmp_path / "urls.txt"
        urls.write_text("/no-such-page/\n/another-missing/\n", encoding="utf-8")
        out = tmp_path / "s.jsonl"
        with override_settings(ROOT_URLCONF="tests.adoption_urls", ALLOWED_HOSTS=[HOST]):
            call_command("seo_snapshot", "--urls", str(urls), "--output", str(out), stdout=io.StringIO(),
                         stderr=io.StringIO())  # fmt: skip
        assert [json.loads(line)["status"] for line in out.read_text().splitlines()[1:3]] == [404, 404]
        assert not NotFoundPath.objects.exists()
        assert not notfound._state.memo and not notfound._state.pending_keys
        notfound.reset()
