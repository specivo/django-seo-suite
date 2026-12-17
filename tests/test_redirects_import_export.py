"""Import and export of redirect rules (F09): file formats, ``seo_import``, ``seo_export``, the importer."""

import csv
import io
import json
from unittest import mock

import pytest
from django.apps import apps as _apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

from seo_suite import cache as seo_cache  # noqa: E402
from seo_suite.contrib.redirects import fileformat, imports  # noqa: E402
from seo_suite.contrib.redirects import importer as importer_module  # noqa: E402
from seo_suite.contrib.redirects.exporter import export_rows, rules_queryset  # noqa: E402
from seo_suite.contrib.redirects.importer import Importer, ImportOptions, RunLimits  # noqa: E402
from seo_suite.contrib.redirects.models import Redirect, RedirectImport  # noqa: E402
from seo_suite.contrib.redirects.validation import check_rule_fields  # noqa: E402
from seo_suite.maintenance import PurgeTarget, purge_registry  # noqa: E402

pytestmark = pytest.mark.django_db

HEADER = ["source", "target", "status"]


def write_csv(tmp_path, rows, header=HEADER, name="rules.csv", bom=False):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows(rows)
    path = tmp_path / name
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + out.getvalue().encode())
    return path


def write_jsonl(tmp_path, rows, header=None, name="rules.jsonl"):
    header = header or {"format": "django-seo-suite", "version": 1, "kind": "redirects"}
    lines = [json.dumps(header)] + [json.dumps(row) for row in rows]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def run_import(path, *args):
    out, err = io.StringIO(), io.StringIO()
    command = None
    try:
        from seo_suite.management.commands.seo_import import Command

        command = Command(stdout=out, stderr=err)
        call_command(command, "redirects", str(path), *args)
        code = command.exit_code
    except CommandError as exc:
        err.write(str(exc))
        code = 1
    return code, out.getvalue(), err.getvalue()


def run_export(*args):
    out = io.StringIO()
    call_command("seo_export", "redirects", *args, stdout=out)
    return out.getvalue()


def saved(source, **kwargs):
    kwargs.setdefault("target", "/new/")
    return Redirect.objects.create(source=source, **kwargs)


# --- formula escaping -----------------------------------------------------------------


class TestEscaping:
    @pytest.mark.parametrize(
        "value",
        ["", "plain", "/path", "=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx", "'=x", "''=x", "'plain", "'"],
    )
    def test_round_trip(self, value):
        assert fileformat.unescape_cell(fileformat.escape_cell(value)) == value

    @pytest.mark.parametrize("value", ["=1+1", "+1", "-1", "@x", "\tx", "\rx", "'=x"])
    def test_dangerous_cells_get_a_quote(self, value):
        assert fileformat.escape_cell(value).startswith("'")

    @pytest.mark.parametrize("value", ["plain", "/path", "'plain", "https://x.example/"])
    def test_other_cells_are_unchanged(self, value):
        assert fileformat.escape_cell(value) == value


# --- reading files ----------------------------------------------------------------------


def read(data: bytes, fmt="csv"):
    return list(fileformat.read_rows(io.BytesIO(data), fmt))


class TestReading:
    def test_csv_rows_are_numbered(self):
        rows = read(b"source,target,status\n/a,/b,301\n\n/c,/d,302\n")
        assert [(row.number, row.line, row.values["source"]) for row in rows] == [(1, 2, "/a"), (2, 4, "/c")]

    def test_bom_is_accepted(self):
        rows = read(b"\xef\xbb\xbfsource,target,status\n/a,/b,301\n")
        assert rows[0].values == {"source": "/a", "target": "/b", "status": "301"}

    def test_header_is_case_insensitive(self):
        assert read(b"Source,TARGET,Status\n/a,/b,301\n")[0].values["source"] == "/a"

    @pytest.mark.parametrize(
        ("data", "message"),
        [
            (b"", "no header"),
            (b"source,target,status,colour\n", "Unknown column"),
            (b"source,target\n", "Missing required"),
            (b"source,target,status,source\n", "named twice"),
        ],
    )
    def test_header_errors(self, data, message):
        with pytest.raises(fileformat.FileError, match=message):
            read(data)

    def test_wrong_cell_count_is_a_row_error(self):
        rows = read(b"source,target,status\n/a,/b\n/c,/d,301\n")
        assert isinstance(rows[0], fileformat.RowError)
        assert rows[0].number == 1
        assert rows[1].values["source"] == "/c"

    def test_overlong_cell_is_a_row_error(self):
        rows = read(b"source,target,status\n/" + b"a" * 5000 + b",/b,301\n")
        assert isinstance(rows[0], fileformat.RowError)

    def test_overlong_line_is_a_file_error(self):
        with pytest.raises(fileformat.FileError, match="longer than"):
            read(b"source,target,status\n" + b"x" * (fileformat.MAX_LINE + 10) + b"\n")

    def test_quoted_newline_in_a_cell(self):
        rows = read(b'source,target,status,note\n/a,/b,301,"two\nlines"\n/c,/d,301,x\n')
        assert rows[0].values["note"] == "two\nlines"
        assert (rows[1].number, rows[1].line) == (2, 4)

    def test_jsonl(self):
        data = (
            b'{"format": "django-seo-suite", "version": 1, "kind": "redirects"}\n'
            b'{"source": "/a", "target": "/b", "status": 301}\n'
        )
        rows = read(data, "jsonl")
        assert rows[0].values == {"source": "/a", "target": "/b", "status": 301}

    @pytest.mark.parametrize(
        ("header", "message"),
        [
            (b"[]", "must be"),
            (b'{"format": "other", "version": 1, "kind": "redirects"}', "must be"),
            (b'{"format": "django-seo-suite", "version": 2, "kind": "redirects"}', "version 2"),
            (b'{"format": "django-seo-suite", "version": true, "kind": "redirects"}', "version True"),
            (b'{"format": "django-seo-suite", "version": 1, "kind": "seopath"}', "seopath"),
            (b"not json", "not a JSON Lines header"),
        ],
    )
    def test_jsonl_header_errors(self, header, message):
        with pytest.raises(fileformat.FileError, match=message):
            read(header + b"\n", "jsonl")

    @pytest.mark.parametrize(
        ("line", "message"),
        [
            (b"[1, 2]", "not a JSON object"),
            (b"{broken", "not valid JSON"),
            (b'{"source": "/a", "colour": "red"}', "unknown key"),
            (b'{"source": "/a", "status": NaN}', "not valid JSON"),
        ],
    )
    def test_jsonl_row_errors(self, line, message):
        data = b'{"format": "django-seo-suite", "version": 1, "kind": "redirects"}\n' + line + b"\n"
        rows = read(data, "jsonl")
        assert isinstance(rows[0], fileformat.RowError)
        assert message in rows[0].message


class TestInspect:
    def test_digest_and_size(self):
        info = fileformat.inspect_file(io.BytesIO(b"abc"))
        assert info.size == 3
        assert len(info.sha256) == 64

    @pytest.mark.parametrize("data", [b"source\xff", b"ok \xc3"])
    def test_not_utf8(self, data):
        with pytest.raises(fileformat.FileError, match="not UTF-8"):
            fileformat.inspect_file(io.BytesIO(data))

    def test_size_cap(self):
        with pytest.raises(fileformat.FileError, match="larger than"):
            fileformat.inspect_file(io.BytesIO(b"x" * 100), max_bytes=10)

    def test_empty(self):
        with pytest.raises(fileformat.FileError, match="empty"):
            fileformat.inspect_file(io.BytesIO(b""))


# --- validation split ---------------------------------------------------------------------


class TestFieldChecks:
    def test_needs_no_query(self):
        rule = Redirect(source="/a/", target="/b", status=301)
        with CaptureQueriesContext(connection) as queries:
            result = check_rule_fields(rule)
        assert result.ok
        assert len(queries) == 0
        assert rule.source == "/a"
        assert len(rule.match_key) == 64

    def test_refuses_what_the_admin_refuses(self):
        assert not check_rule_fields(Redirect(source="/a", target="//evil.example", status=301)).ok
        assert not check_rule_fields(Redirect(source="/a?x", target="/b", status=301)).ok
        assert not check_rule_fields(Redirect(source="(a+)+", match_type="regex", target="/b", status=301)).ok


# --- export ---------------------------------------------------------------------------------


class TestExport:
    def test_csv_to_stdout(self):
        saved("/a", target="/b", note='=HYPERLINK("x")')
        out = run_export()
        rows = list(csv.reader(io.StringIO(out)))
        assert rows[0] == list(fileformat.CSV_COLUMNS)
        assert rows[1][:3] == ["/a", "/b", "301"]
        assert rows[1][-1].startswith("'=")

    def test_jsonl_file(self, tmp_path):
        saved("/a", target="/b", hits=0)
        path = tmp_path / "out.jsonl"
        out = run_export("-o", str(path))
        assert "1 redirect rules written" in out
        lines = path.read_text().splitlines()
        assert json.loads(lines[0]) == {"format": "django-seo-suite", "version": 1, "kind": "redirects"}
        row = json.loads(lines[1])
        assert row["source"] == "/a"
        assert "pk" not in row and "id" not in row
        assert row["created_at"]

    def test_filters(self):
        saved("/a", site_id=2)
        saved("/b")
        saved("/c", auto_created=True)
        assert [row["source"] for row in export_rows(rules_queryset(site=2))] == ["/a"]
        assert [row["source"] for row in export_rows(rules_queryset(auto=True))] == ["/c"]
        assert [row["source"] for row in export_rows(rules_queryset(auto=False))] == ["/a", "/b"]

    def test_keyset_walk_reads_in_chunks(self):
        Redirect.objects.bulk_create([Redirect(source=f"/p{i}", target="/new/") for i in range(25)], batch_size=500)
        with CaptureQueriesContext(connection) as queries:
            rows = list(export_rows(chunk=10))
        assert len(rows) == 25
        assert len(queries) == 3
        assert all("OFFSET" not in query["sql"].upper() for query in queries)

    def test_unknown_kind_is_a_usage_error(self):
        with pytest.raises(CommandError):
            call_command("seo_export", "seopath")


# --- round trips ----------------------------------------------------------------------------


def _snapshot():
    fields = ("source", "target", "status", "match_type", "site_id", "language", "keep_query", "enabled")
    return sorted(Redirect.objects.values_list(*fields, "auto_created", "note"))


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
def test_lossless_round_trip(tmp_path, fmt):
    saved("/a", target="/b", note="=1+1 a formula")
    saved("/c", target="https://example.com/x", status=302, keep_query=False, site_id=3, language="en-us")
    saved("/d", target="", status=410, enabled=False, note="-minus")
    saved("/e", target="/f", auto_created=True, note="@at\ttab")
    saved(r"/blog/(\d+)", match_type="regex", target=r"/news/\1", note="'=quoted")
    before = _snapshot()
    path = tmp_path / f"all.{fmt}"
    run_export("-o", str(path))
    Redirect.objects.all().delete()
    code, out, err = run_import(path, "--allow-external-hosts", "example.com")
    assert code == 0, err
    assert _snapshot() == before


# --- import -----------------------------------------------------------------------------------


class TestImport:
    def test_creates_rules(self, tmp_path):
        path = write_csv(tmp_path, [["/a", "/b", "301"], ["/old/", "/new/", "308"]])
        code, out, _err = run_import(path)
        assert code == 0
        assert "2 created" in out
        assert Redirect.objects.get(source="/old").status == 308

    def test_optional_columns(self, tmp_path):
        header = [*HEADER, "match_type", "site_id", "language", "keep_query", "enabled", "auto_created", "note"]
        path = write_csv(tmp_path, [["/a", "/b", "302", "exact", "2", "en_US", "no", "false", "true", "hi"]], header)
        assert run_import(path)[0] == 0
        rule = Redirect.objects.get()
        assert (rule.site_id, rule.language, rule.keep_query, rule.enabled, rule.auto_created, rule.note) == (
            2,
            "en-us",
            False,
            False,
            True,
            "hi",
        )

    def test_dry_run_writes_nothing(self, tmp_path):
        path = write_csv(tmp_path, [["/a", "/b", "301"], ["/c", "/d", "301"]])
        code, out, _err = run_import(path, "--dry-run")
        assert code == 0
        assert "2 would be created" in out
        assert not Redirect.objects.exists()
        assert not RedirectImport.objects.exists()

    def test_row_errors_are_reported_and_valid_rows_imported(self, tmp_path):
        rows = [["/a", "/b", "301"], ["/c", "//evil.example", "301"], ["/d", "/e", "999"], ["/f", "/g", "301"]]
        errors = tmp_path / "errors.csv"
        code, out, err = run_import(write_csv(tmp_path, rows), "--errors", str(errors))
        assert code == 1
        assert "2 created" in out and "2 not imported" in out
        assert "row 2:" in err and "row 3:" in err
        with errors.open(newline="") as handle:
            problems = list(csv.DictReader(handle))
        assert [problem["row"] for problem in problems] == ["2", "3"]
        assert set(Redirect.objects.values_list("source", flat=True)) == {"/a", "/f"}

    def test_file_error_writes_nothing(self, tmp_path):
        path = write_csv(tmp_path, [["/a", "/b", "301"]], header=[*HEADER, "colour"])
        code, _out, err = run_import(path)
        assert code == 1
        assert "Unknown column" in err
        assert not Redirect.objects.exists()

    def test_invalid_utf8_writes_nothing(self, tmp_path):
        path = tmp_path / "bad.csv"
        path.write_bytes(b"source,target,status\n/a,/b,301\n/c\xff,/d,301\n")
        assert run_import(path)[0] == 1
        assert not Redirect.objects.exists()

    def test_jsonl_version_error_writes_nothing(self, tmp_path):
        path = write_jsonl(
            tmp_path,
            [{"source": "/a", "target": "/b", "status": 301}],
            header={"format": "django-seo-suite", "version": 9, "kind": "redirects"},
        )
        assert run_import(path)[0] == 1
        assert not Redirect.objects.exists()

    def test_jsonl_wrong_types(self, tmp_path):
        rows = [{"source": ["/a"], "target": "/b", "status": 301}, {"source": "/c", "target": "/d", "status": "301"}]
        code, _out, err = run_import(write_jsonl(tmp_path, rows))
        assert code == 1
        assert "source must be text" in err
        assert Redirect.objects.filter(source="/c").exists()

    def test_duplicate_keys_last_row_wins(self, tmp_path):
        path = write_csv(tmp_path, [["/a", "/first", "301"], ["/a/", "/second", "301"]])
        code, out, err = run_import(path)
        assert code == 0
        assert "replaced by row 2" in err
        assert Redirect.objects.get().target == "/second"

    def test_merge_keeps_counters(self, tmp_path):
        rule = saved("/a", target="/old", auto_created=True, hits=7)
        code, out, _err = run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))
        assert code == 0 and "1 updated" in out
        rule.refresh_from_db()
        assert (rule.target, rule.hits) == ("/b", 7)

    def test_unchanged_rows(self, tmp_path):
        saved("/a", target="/b")
        assert "1 unchanged" in run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))[1]

    def test_missing_columns_keep_stored_values(self, tmp_path):
        saved("/a", target="/old", note="keep me", keep_query=False, auto_created=True)
        run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))
        rule = Redirect.objects.get()
        assert (rule.target, rule.note, rule.keep_query) == ("/b", "keep me", False)

    def test_hand_written_rules_are_kept(self, tmp_path):
        saved("/a", target="/mine")
        code, out, err = run_import(write_csv(tmp_path, [["/a", "/theirs", "301"]]))
        assert code == 0
        assert "1 kept" in out and "--overwrite" in err
        assert Redirect.objects.get().target == "/mine"

    def test_overwrite(self, tmp_path):
        saved("/a", target="/mine")
        code, out, _err = run_import(write_csv(tmp_path, [["/a", "/theirs", "301"]]), "--overwrite")
        assert code == 0 and "1 updated" in out
        assert Redirect.objects.get().target == "/theirs"

    def test_rules_are_scoped_by_site_and_language(self, tmp_path):
        saved("/a", target="/x")
        header = [*HEADER, "site_id", "language"]
        run_import(write_csv(tmp_path, [["/a", "/y", "301", "2", ""], ["/a", "/z", "301", "", "de"]], header))
        assert Redirect.objects.count() == 3

    def test_site_map(self, tmp_path):
        header = [*HEADER, "site_id"]
        path = write_csv(tmp_path, [["/a", "/b", "301", "1"], ["/c", "/d", "301", ""]], header)
        assert run_import(path, "--site-map", "1:5", "--site-map", "all:6")[0] == 0
        assert dict(Redirect.objects.values_list("source", "site_id")) == {"/a": 5, "/c": 6}

    def test_regex_rules_are_checked(self, tmp_path):
        header = [*HEADER, "match_type"]
        rows = [[r"/n/(\d+)", r"/news/\1", "301", "regex"], ["(a+)+", "/b", "301", "regex"]]
        code, _out, err = run_import(write_csv(tmp_path, rows, header))
        assert code == 1
        assert "row 2:" in err
        assert Redirect.objects.get().match_type == "regex"

    def test_cache_generation_is_bumped(self, tmp_path):
        with mock.patch.object(importer_module, "invalidate_redirects") as invalidate:
            run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))
        assert invalidate.call_count == 1

    def test_cached_lookup_sees_the_import(self, tmp_path, settings, django_capture_on_commit_callbacks):
        settings.SEO_SUITE = {**getattr(settings, "SEO_SUITE", {}), "CACHE_TTL": 300}
        from seo_suite.contrib.redirects import match

        saved("/a", target="/old", auto_created=True)
        assert match("/a", None).target == "/old"
        before = seo_cache.safe_redirects_generation()
        with django_capture_on_commit_callbacks(execute=True):
            run_import(write_csv(tmp_path, [["/a", "/new", "301"]]))
        assert seo_cache.safe_redirects_generation() != before
        assert match("/a", None).target == "/new"

    def test_no_invalidation_when_nothing_changed(self, tmp_path):
        saved("/a", target="/b")
        with mock.patch.object(importer_module, "invalidate_redirects") as invalidate:
            run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))
        invalidate.assert_not_called()

    def test_format_from_flag(self, tmp_path):
        path = write_csv(tmp_path, [["/a", "/b", "301"]], name="rules.txt")
        assert run_import(path)[0] == 1
        assert run_import(path, "--format", "csv")[0] == 0

    def test_missing_file(self, tmp_path):
        assert run_import(tmp_path / "nope.csv")[0] == 1


class TestTargetsInImports:
    def test_external_hosts_are_refused_unless_allowed(self, tmp_path):
        path = write_csv(
            tmp_path, [["/a", "https://other.example/x", "301"], ["/b", "https://sub.mine.example/", "301"]]
        )
        code, _out, err = run_import(path)
        assert code == 1
        assert "other.example is not allowed" in err
        assert not Redirect.objects.exists()
        assert run_import(path, "--allow-external-hosts", "other.example,.mine.example", "--restart")[0] == 0
        assert Redirect.objects.count() == 2

    def test_regex_external_target_host(self, tmp_path):
        header = [*HEADER, "match_type"]
        path = write_csv(tmp_path, [[r"/n/(\d+)", r"https://evil.example/\1", "301", "regex"]], header)
        assert run_import(path)[0] == 1

    @pytest.mark.parametrize("target", ["/a/../admin/", "/./x", "/x/%2e%2e/y", "//evil.example/", "/\\evil.example"])
    def test_unsafe_internal_targets(self, tmp_path, target):
        assert run_import(write_csv(tmp_path, [["/src", target, "301"]]))[0] == 1
        assert not Redirect.objects.exists()

    @pytest.mark.parametrize("target", ["javascript:alert(1)", "data:text/html,x", "ftp://x.example/"])
    def test_other_schemes(self, tmp_path, target):
        assert run_import(write_csv(tmp_path, [["/src", target, "301"]]), "--allow-external-hosts", "*")[0] == 1


class TestLoops:
    def test_loop_with_a_stored_rule_is_refused(self, tmp_path):
        saved("/b", target="/a")
        code, _out, err = run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))
        assert code == 1
        assert "loop" in err
        assert not Redirect.objects.filter(source="/a").exists()

    def test_loop_inside_the_file_is_refused(self, tmp_path):
        code, _out, _err = run_import(
            write_csv(tmp_path, [["/x", "/y", "301"], ["/y", "/x", "301"], ["/p", "/q", "301"]])
        )
        assert code == 1
        assert list(Redirect.objects.values_list("source", flat=True)) == ["/p"]

    def test_loop_across_batches_is_refused(self, tmp_path):
        path = write_csv(tmp_path, [["/x", "/y", "301"], ["/y", "/x", "301"]])
        assert run_import(path, "--batch-size", "1")[0] == 1
        assert list(Redirect.objects.values_list("source", flat=True)) == ["/x"]

    def test_self_redirect(self, tmp_path):
        assert run_import(write_csv(tmp_path, [["/a/", "/a", "301"]]))[0] == 1

    def test_long_chain_through_stored_rules(self, tmp_path):
        for i in range(11):
            saved(f"/c{i}", target=f"/c{i + 1}")
        assert run_import(write_csv(tmp_path, [["/start", "/c0", "301"]]))[0] == 1

    def test_chain_is_allowed(self, tmp_path):
        saved("/b", target="/c")
        assert run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))[0] == 0

    def test_loop_on_one_site_through_an_all_sites_rule(self, tmp_path):
        saved("/b", target="/a", site_id=7)
        assert run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))[0] == 1

    def test_loop_in_a_language(self, tmp_path):
        saved("/b", target="/a", language="de")
        assert run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))[0] == 1

    def test_shadowed_rule_does_not_loop(self, tmp_path):
        # On site 7 /a has its own rule, so the all-sites /a -> /b never answers there.
        saved("/a", target="/elsewhere", site_id=7)
        saved("/b", target="/a", site_id=7)
        assert run_import(write_csv(tmp_path, [["/a", "/b", "301"]]))[0] == 0

    def test_disabling_a_rule_breaks_the_loop(self, tmp_path):
        saved("/b", target="/a", auto_created=True)
        header = [*HEADER, "enabled"]
        path = write_csv(tmp_path, [["/b", "/a", "301", "false"], ["/a", "/b", "301", "true"]], header)
        assert run_import(path)[0] == 0


class TestReplace:
    def test_sweeps_rules_missing_from_the_file(self, tmp_path):
        saved("/keep", target="/x")
        saved("/gone", target="/y")
        saved("/gone2", target="/z", site_id=2)
        code, out, _err = run_import(
            write_csv(tmp_path, [["/keep", "/x", "301"], ["/new", "/n", "301"]]), "--mode", "replace"
        )
        assert code == 0
        assert "1 deleted" in out
        # the file speaks for "all sites" only, so site 2's rule stays
        assert set(Redirect.objects.values_list("source", flat=True)) == {"/keep", "/new", "/gone2"}

    def test_only_the_sites_in_the_file_are_swept(self, tmp_path):
        saved("/all", target="/x")
        saved("/s2", target="/x", site_id=2)
        saved("/s3", target="/x", site_id=3)
        path = write_csv(tmp_path, [["/new", "/n", "301", "2"]], [*HEADER, "site_id"])
        assert run_import(path, "--mode", "replace")[0] == 0
        assert set(Redirect.objects.values_list("source", flat=True)) == {"/all", "/new", "/s3"}

    def test_regex_rules_survive_a_replace_without_the_regex_permission(self, tmp_path):
        saved(r"/n/(\d+)", match_type="regex", target=r"/x/\1")
        saved("/old", target="/x")
        path = write_csv(tmp_path, [["/a", "/b", "301"]])
        options = ImportOptions(fmt="csv", mode="replace", allow_regex=False)
        Importer(lambda: open(path, "rb"), options).run()  # noqa: SIM115 - the importer closes it
        assert set(Redirect.objects.values_list("source", flat=True)) == {"/a", r"/n/(\d+)"}

    def test_replace_overwrites_hand_written_rules(self, tmp_path):
        saved("/a", target="/mine")
        run_import(write_csv(tmp_path, [["/a", "/theirs", "301"]]), "--mode", "replace")
        assert Redirect.objects.get().target == "/theirs"

    def test_dry_run_counts_and_deletes_nothing(self, tmp_path):
        saved("/gone", target="/y")
        code, out, _err = run_import(write_csv(tmp_path, [["/a", "/b", "301"]]), "--mode", "replace", "--dry-run")
        assert code == 0 and "1 would be deleted" in out
        assert list(Redirect.objects.values_list("source", flat=True)) == ["/gone"]

    def test_skipped_when_a_row_has_an_error(self, tmp_path):
        saved("/gone", target="/y")
        saved("/bad", target="/kept")
        path = write_csv(tmp_path, [["/a", "/b", "301"], ["/bad", "//evil.example", "301"]])
        code, out, _err = run_import(path, "--mode", "replace")
        assert code == 1
        assert "no rule was deleted" in out
        assert set(Redirect.objects.values_list("source", flat=True)) == {"/a", "/gone", "/bad"}

    def test_rules_added_during_the_sweep_are_kept(self, tmp_path):
        saved("/old", target="/y")
        path = write_csv(tmp_path, [["/a", "/b", "301"]])
        original = Importer._file_keys

        def keys_then_add(self):
            result = original(self)
            saved("/added-meanwhile", target="/z")
            return result

        with mock.patch.object(Importer, "_file_keys", keys_then_add):
            run_import(path, "--mode", "replace")
        assert set(Redirect.objects.values_list("source", flat=True)) == {"/a", "/added-meanwhile"}

    def test_sweep_in_chunks(self, tmp_path):
        Redirect.objects.bulk_create([Redirect(source=f"/g{i}", target="/x") for i in range(30)], batch_size=500)
        with mock.patch.object(importer_module, "SWEEP_CHUNK", 7):
            code, out, _err = run_import(write_csv(tmp_path, [["/a", "/b", "301"]]), "--mode", "replace")
        assert code == 0 and "30 deleted" in out
        assert Redirect.objects.count() == 1


class TestResume:
    def rows(self, count):
        return [[f"/p{i}", f"/t{i}", "301"] for i in range(count)]

    def test_max_seconds_stops_and_the_same_command_continues(self, tmp_path):
        path = write_csv(tmp_path, self.rows(5))
        code, out, _err = run_import(path, "--batch-size", "2", "--max-seconds", "0")
        assert code == 2
        assert "--start-row 3" in out
        assert Redirect.objects.count() == 2
        code, _out, err = run_import(path, "--batch-size", "2", "--max-seconds", "0")
        assert code == 2 and "Continuing at row 3" in err
        assert run_import(path, "--batch-size", "2")[0] == 0
        assert Redirect.objects.count() == 5
        code, out, _err = run_import(path, "--batch-size", "2")
        assert code == 0 and "Already imported" in out

    def test_restart(self, tmp_path):
        path = write_csv(tmp_path, self.rows(3))
        run_import(path)
        Redirect.objects.filter(source="/p0").delete()
        assert "1 created" in run_import(path, "--restart")[1]

    def test_start_row(self, tmp_path):
        path = write_csv(tmp_path, self.rows(4))
        assert run_import(path, "--start-row", "3")[0] == 0
        assert set(Redirect.objects.values_list("source", flat=True)) == {"/p2", "/p3"}

    def test_other_options_are_another_import(self, tmp_path):
        path = write_csv(tmp_path, self.rows(2))
        run_import(path)
        assert "Already imported" not in run_import(path, "--overwrite")[1]

    def test_a_killed_run_resumes_after_its_last_committed_batch(self, tmp_path):
        path = write_csv(tmp_path, self.rows(6))
        original = Importer._save_progress
        calls = []

        def die_on_second_batch(self, *args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("killed")
            return original(self, *args, **kwargs)

        with mock.patch.object(Importer, "_save_progress", die_on_second_batch), pytest.raises(RuntimeError):
            run_import(path, "--batch-size", "2")
        assert Redirect.objects.count() == 2  # the second batch rolled back with its progress
        assert RedirectImport.objects.get().next_row == 3
        code, out, _err = run_import(path, "--batch-size", "2")
        assert code == 0 and "4 created" in out
        assert Redirect.objects.count() == 6

    def test_two_runs_at_once_are_harmless(self, tmp_path):
        path = write_csv(tmp_path, self.rows(4))
        options = ImportOptions(fmt="csv", batch_size=2)
        inner_done = []
        original = Importer._batch_once

        def run_second_copy_inside(self, items):
            if not inner_done:
                inner_done.append(1)
                Importer(lambda: open(path, "rb"), options).run()  # noqa: SIM115
            return original(self, items)

        with mock.patch.object(Importer, "_batch_once", run_second_copy_inside):
            report = Importer(lambda: open(path, "rb"), options).run()  # noqa: SIM115
        assert report.done
        assert Redirect.objects.count() == 4
        assert report.counts["unchanged"] == 4

    def test_progress_row_holds_counts(self, tmp_path):
        path = write_csv(tmp_path, self.rows(3) + [["/bad", "//x", "301"]])
        run_import(path)
        job = RedirectImport.objects.get()
        assert job.finished
        assert (job.counts["created"], job.counts["errors"]) == (3, 1)
        assert job.errors[0]["row"] == 4


class TestScale:
    def test_queries_per_batch_are_bounded(self, tmp_path):
        rows = [[f"/p{i}", f"/t{i}", "301"] for i in range(1000)]
        path = write_csv(tmp_path, rows)
        options = ImportOptions(fmt="csv")
        with CaptureQueriesContext(connection) as queries:
            Importer(lambda: open(path, "rb"), options).run()  # noqa: SIM115
        assert Redirect.objects.count() == 1000
        reads = [query for query in queries.captured_queries if query["sql"].startswith("SELECT")]
        # the scope catalogue once, then per batch of 500: the stored rules and the loop walk (500 keys per IN)
        assert len(reads) <= 2 + 2 * 3
        assert all("OFFSET" not in query["sql"] for query in reads)

    def test_digest_set(self):
        digests = importer_module._DigestSet()
        with mock.patch.object(importer_module, "SORT_RUN", 3):
            for value in (5, 1, 9, 7, 3, 11, 2):
                digests.add(value)
            digests.close()
        assert len(digests) == 7
        assert all(digests.contains(value) for value in (1, 2, 3, 5, 7, 9, 11))
        assert not digests.contains(4)

    def test_run_limits(self, tmp_path):
        path = write_csv(tmp_path, [[f"/p{i}", "/t", "301"] for i in range(5)])
        report = Importer(
            lambda: open(path, "rb"),  # noqa: SIM115
            ImportOptions(fmt="csv", batch_size=2),
            limits=RunLimits(start_row=2, max_seconds=0),
        ).run()
        assert (report.next_row, report.done) == (4, False)


# --- purge and cleanup --------------------------------------------------------------------------


class TestPurge:
    def test_imports_target_is_registered(self):
        target = purge_registry.get("imports")
        assert target.model is RedirectImport
        assert target.retention_days() == imports.RETENTION_DAYS
        assert target.after_purge is imports.remove_orphan_files

    @pytest.mark.django_db(transaction=True)
    def test_seo_purge_runs_the_after_purge_step(self):
        target = purge_registry.get("imports")
        try:
            with mock.patch.object(imports, "remove_orphan_files") as cleanup:
                purge_registry.register(PurgeTarget(**{**target.__dict__, "after_purge": cleanup}))
                call_command("seo_purge", "imports", "--older-than", "1", stdout=io.StringIO())
                cleanup.assert_called_once()
                cleanup.reset_mock()
                call_command("seo_purge", "imports", "--older-than", "1", "--dry-run", stdout=io.StringIO())
                cleanup.assert_not_called()
        finally:
            purge_registry.register(target)  # the registry is global: leave the real target behind

    def test_after_purge_errors_are_logged(self, caplog):
        target = PurgeTarget(name="x", queryset=RedirectImport, after_purge=mock.Mock(side_effect=OSError("disk")))
        target.run_after_purge()
        assert "after-purge step of x failed" in caplog.text

    def test_orphan_files_are_removed(self, settings, tmp_path):
        settings.MEDIA_ROOT = str(tmp_path)
        live = RedirectImport.objects.create(token="a" * 32, file_name="x")
        done = RedirectImport.objects.create(token="b" * 32, phase="done")
        for token in (live.token, done.token, "c" * 32):
            imports.store_upload(io.BytesIO(b"data"), token)
        with mock.patch.object(imports, "_modified", return_value=imports.timezone.now() - imports.ORPHAN_GRACE * 2):
            assert imports.remove_orphan_files() == 2
        assert [p.name for p in (tmp_path / imports.UPLOAD_DIR).iterdir()] == [f"{live.token}.upload"]

    def test_recent_files_are_not_orphans(self, settings, tmp_path):
        settings.MEDIA_ROOT = str(tmp_path)
        imports.store_upload(io.BytesIO(b"data"), "d" * 32)
        assert imports.remove_orphan_files() == 0

    def test_no_upload_directory(self, settings, tmp_path):
        settings.MEDIA_ROOT = str(tmp_path)
        assert imports.remove_orphan_files() == 0


# --- request cost and install ---------------------------------------------------------------------


class TestRequestCost:
    @pytest.mark.parametrize(("url", "status"), [("/en/about/", 200), ("/no-such-page/", 404)])
    def test_import_state_adds_no_query_to_responses(self, client, url, status):
        client.get(url)  # warm up: the site cache of django.contrib.sites
        with CaptureQueriesContext(connection) as before:
            first = client.get(url)
        RedirectImport.objects.create(token="e" * 32, file_name="x", counts={"read": 5})
        with CaptureQueriesContext(connection) as after:
            second = client.get(url)
        assert first.status_code == second.status_code == status
        assert first.content == second.content
        assert len(after) == len(before)
        assert not any("redirectimport" in query["sql"].lower() for query in after.captured_queries)


# --- review follow-ups ----------------------------------------------------------------


class TestNumbers:
    @pytest.mark.parametrize("value", ["²", "-1", "1e3", "1.0", "99999999999", "٣", "2147483648", "0"])
    @pytest.mark.parametrize("column", ["site_id", "status"])
    def test_odd_integers_are_a_row_error_not_a_crash(self, tmp_path, value, column):
        row = {"source": "/a", "target": "/b", "status": "301", "site_id": ""}
        row[column] = value
        path = write_csv(tmp_path, [list(row.values())], [*HEADER, "site_id"])
        code, _out, err = run_import(path)
        assert code == 1 and "row 1:" in err
        assert not Redirect.objects.exists()

    @pytest.mark.parametrize("value", [-1, 2**31, 10**30, 1.5, True, "x"])
    def test_jsonl_site_id_out_of_range(self, tmp_path, value):
        path = write_jsonl(tmp_path, [{"source": "/a", "target": "/b", "status": 301, "site_id": value}])
        code, _out, err = run_import(path)
        assert code == 1 and "site_id" in err
        assert not Redirect.objects.exists()

    def test_largest_site_id_is_accepted(self, tmp_path):
        path = write_jsonl(tmp_path, [{"source": "/a", "target": "/b", "status": 301, "site_id": 2**31 - 1}])
        assert run_import(path)[0] == 0
        assert Redirect.objects.get().site_id == 2**31 - 1


class TestWholeFileFirst:
    def test_a_broken_quote_late_in_the_file_imports_nothing(self, tmp_path):
        path = tmp_path / "a.csv"
        path.write_bytes(b'source,target,status\n/a,/b,301\n/c,/d,301\n/e,"/f,301\n/g,/h,301\n')
        code, _out, err = run_import(path, "--batch-size", "1")
        assert code == 1 and "Nothing was imported" in err
        assert not Redirect.objects.exists() and not RedirectImport.objects.exists()

    def test_an_overlong_jsonl_line_late_in_the_file_imports_nothing(self, tmp_path):
        rows = [{"source": f"/p{i}", "target": "/t", "status": 301} for i in range(3)]
        rows.append({"source": "/x", "target": "/t", "status": 301, "note": "n" * (fileformat.MAX_LINE + 10)})
        code, _out, err = run_import(write_jsonl(tmp_path, rows), "--batch-size", "1")
        assert code == 1 and "Nothing was imported" in err
        assert not Redirect.objects.exists()


class TestReplaceSafety:
    @pytest.mark.parametrize("body", [b"source,target,status\n", b"source,target,status\n/a,//evil,301\n"])
    def test_a_file_without_rules_deletes_nothing(self, tmp_path, body):
        saved("/x")
        path = tmp_path / "a.csv"
        path.write_bytes(body)
        code, out, _err = run_import(path, "--mode", "replace")
        assert code == 1 and "replace skipped" in out
        assert Redirect.objects.filter(source="/x").exists()

    def test_empty_file_in_merge_mode_is_fine(self, tmp_path):
        path = tmp_path / "a.csv"
        path.write_bytes(b"source,target,status\n\n")
        code, out, _err = run_import(path)
        assert code == 0 and "0 rows read" in out
        assert RedirectImport.objects.get().finished

    def test_replace_resumes_in_the_sweep_phase(self, tmp_path):
        for i in range(7):
            saved(f"/g{i}")
        path = write_csv(tmp_path, [["/a", "/b", "301"]])
        with mock.patch.object(importer_module, "SWEEP_CHUNK", 2):
            code, out, _err = run_import(path, "--mode", "replace", "--max-seconds", "0")
            assert code == 2 and "2 deleted" in out
            assert RedirectImport.objects.get().phase == RedirectImport.PHASE_SWEEP
            saved("/late")  # added after the sweep began: must survive
            codes = []
            while not codes or codes[-1] == 2:
                codes.append(run_import(path, "--mode", "replace", "--max-seconds", "0")[0])
                assert len(codes) < 10
        assert codes[-1] == 0
        assert set(Redirect.objects.values_list("source", flat=True)) == {"/a", "/late"}
        assert run_import(path, "--mode", "replace")[1].startswith("Already imported")

    def test_dry_run_sweep_over_several_chunks_deletes_nothing(self, tmp_path):
        for i in range(6):
            saved(f"/g{i}")
        with mock.patch.object(importer_module, "SWEEP_CHUNK", 2):
            code, out, _err = run_import(write_csv(tmp_path, [["/a", "/b", "301"]]), "--mode", "replace", "--dry-run")
        assert code == 0 and "6 would be deleted" in out
        assert Redirect.objects.count() == 6


class TestDryRunLimits:
    def test_dry_run_stopped_by_time_points_at_start_row(self, tmp_path):
        path = write_csv(tmp_path, [[f"/p{i}", "/t", "301"] for i in range(4)])
        code, out, _err = run_import(path, "--dry-run", "--batch-size", "2", "--max-seconds", "0")
        assert code == 2 and "--start-row 3" in out and "same command again" not in out
        assert not RedirectImport.objects.exists()
        code, out, _err = run_import(path, "--dry-run", "--start-row", "3")
        assert code == 0 and "2 rows read" in out

    def test_dry_run_is_less_strict_across_batches(self, tmp_path):  # documented limit
        path = write_csv(tmp_path, [["/x", "/y", "301"], ["/y", "/x", "301"]])
        assert run_import(path, "--dry-run", "--batch-size", "1")[0] == 0
        assert run_import(path, "--batch-size", "1")[0] == 1


class TestIntegrityRetry:
    @staticmethod
    def _stale_stored(rule_kwargs):
        original = Importer._stored
        calls = []

        def stale(self, keys):
            found = original(self, keys)  # planned without the rival rule ...
            if not calls:
                calls.append(1)
                saved("/a", **rule_kwargs)  # ... which another writer adds before our INSERT
            return found

        return stale

    def test_rival_auto_rule_is_updated_on_retry(self, tmp_path):
        with mock.patch.object(Importer, "_stored", self._stale_stored({"target": "/other", "auto_created": True})):
            code, out, _err = run_import(write_csv(tmp_path, [["/a", "/new", "301"]]))
        assert code == 0 and "1 updated" in out and "0 created" in out
        assert Redirect.objects.get().target == "/new"

    def test_rival_hand_written_rule_is_kept_on_retry(self, tmp_path):
        rows = [["/a", "/new", "301"], ["/b", "/c", "301"]]
        with mock.patch.object(Importer, "_stored", self._stale_stored({"target": "/other"})):
            code, out, _err = run_import(write_csv(tmp_path, rows))
        assert code == 0 and "1 created" in out and "1 kept" in out
        assert Redirect.objects.get(source="/a").target == "/other"

    def test_a_second_integrity_error_propagates_and_progress_is_not_saved(self, tmp_path):
        from django.db import IntegrityError

        path = write_csv(tmp_path, [["/a", "/b", "301"]])
        with (
            mock.patch("django.db.models.query.QuerySet.bulk_create", side_effect=IntegrityError("x")),
            pytest.raises(IntegrityError),
        ):
            run_import(path)
        assert RedirectImport.objects.get().next_row == 1


def argv_exit(*args):
    from seo_suite.management.commands.seo_import import Command

    try:
        # run_from_argv closes every connection when it ends, which would end the test's transaction
        with mock.patch("django.db.connections.close_all"):
            Command().run_from_argv(["manage.py", "seo_import", "redirects", *map(str, args)])
    except SystemExit as exc:
        return exc.code
    return 0


class TestCommandLine:
    def test_process_exit_codes(self, tmp_path, capsys):
        path = write_csv(tmp_path, [[f"/p{i}", "/t", "301"] for i in range(3)])
        assert argv_exit(path, "--batch-size", 1, "--max-seconds", 0) == 2
        assert argv_exit(path, "--batch-size", 1) == 0
        assert argv_exit(path) == 0  # already imported
        assert argv_exit(tmp_path / "missing.csv") == 1
        assert argv_exit(write_csv(tmp_path, [["/a", "//evil.example", "301"]], name="bad.csv")) == 1

    @pytest.mark.parametrize(
        "args",
        [
            ["--batch-size", "501"],
            ["--batch-size", "0"],
            ["--max-seconds", "-1"],
            ["--site-map", "bad"],
            ["--site-map", "0:1"],
            ["--start-row", "0"],
            ["--mode", "other"],
            ["--format", "xml"],
        ],
    )
    def test_usage_errors_exit_1_and_write_nothing(self, tmp_path, capsys, args):
        path = write_csv(tmp_path, [["/a", "/b", "301"]])
        assert argv_exit(path, *args) == 1
        assert not Redirect.objects.exists() and not RedirectImport.objects.exists()


class TestExportCommand:
    def test_filters(self):
        saved("/a", site_id=2)
        saved("/b")
        saved("/c", auto_created=True)

        def sources(*args):
            return [row[0] for row in list(csv.reader(io.StringIO(run_export(*args))))[1:]]

        assert sources("--site", "2") == ["/a"]  # the all-sites rule /b is not included
        assert sources("--manual-only") == ["/a", "/b"]
        assert sources("--auto-only") == ["/c"]
        assert sources("--site", "2", "--auto-only") == []

    @pytest.mark.parametrize("args", [["--auto-only", "--manual-only"], ["--format", "xml"]])
    def test_usage_errors(self, args):
        with pytest.raises(CommandError):
            run_export(*args)

    def test_empty_export_is_just_the_header(self):
        assert list(csv.reader(io.StringIO(run_export()))) == [list(fileformat.CSV_COLUMNS)]

    def test_format_from_extension_and_flag_wins(self, tmp_path):
        saved("/a")
        path = tmp_path / "x.jsonl"
        run_export("-o", str(path))
        assert path.read_text().startswith('{"format"')
        run_export("-o", str(path), "--format", "csv")
        assert path.read_text().startswith("source,")


class TestStoredRules:
    def test_exact_row_never_touches_a_stored_regex_rule(self, tmp_path):
        saved(r"/n/(\d+)", match_type="regex", target=r"/x/\1", auto_created=True)
        code, out, _err = run_import(write_csv(tmp_path, [[r"/n/(\d+)", "/y", "301"]]))
        assert code == 0 and "1 created" in out
        assert dict(Redirect.objects.values_list("match_type", "target")) == {"exact": "/y", "regex": r"/x/\1"}

    def test_jsonl_counters_and_times_in_the_file_are_ignored(self, tmp_path):
        rule = saved("/a", target="/old", auto_created=True, hits=7)
        created = rule.created_at
        row = {
            "source": "/a",
            "target": "/new",
            "status": 301,
            "hits": 999,
            "created_at": "2001-01-01T00:00:00+00:00",
            "last_hit_at": "2001-01-01T00:00:00+00:00",
            "updated_at": "2001-01-01T00:00:00+00:00",
        }
        assert run_import(write_jsonl(tmp_path, [row]))[0] == 0
        rule.refresh_from_db()
        assert (rule.hits, rule.target, rule.created_at, rule.last_hit_at) == (7, "/new", created, None)

    def test_three_rows_with_one_key_last_wins(self, tmp_path):
        rows = [["/a", "/b", "301"], ["/a/", "/c", "301"], ["/a", "/d", "302"]]
        code, out, err = run_import(write_csv(tmp_path, rows))
        assert code == 0 and err.count("replaced by row") == 2
        assert (Redirect.objects.get().target, Redirect.objects.get().status) == ("/d", 302)


class TestInvalidation:
    def test_once_even_when_a_later_batch_fails(self, tmp_path):
        path = write_csv(tmp_path, [[f"/p{i}", "/t", "301"] for i in range(4)])
        original = Importer._batch_once
        calls = []

        def fail_second(self, items):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("boom")
            return original(self, items)

        with (
            mock.patch.object(Importer, "_batch_once", fail_second),
            mock.patch.object(importer_module, "invalidate_redirects") as invalidate,
            pytest.raises(RuntimeError),
        ):
            run_import(path, "--batch-size", "2")
        assert invalidate.call_count == 1

    def test_when_only_the_sweep_deleted(self, tmp_path):
        saved("/a", target="/b")
        saved("/gone")
        with mock.patch.object(importer_module, "invalidate_redirects") as invalidate:
            run_import(write_csv(tmp_path, [["/a", "/b", "301"]]), "--mode", "replace")
        assert invalidate.call_count == 1


class TestHostileValues:
    @pytest.mark.parametrize(
        ("column", "value"),
        [
            ("source", "/a\x00b"),
            ("target", "/b\x01"),
            ("note", "x\x00"),
            ("source_object", "a\x1b"),
            ("note", "\ud800"),
        ],
    )
    def test_control_characters_and_surrogates_are_row_errors(self, tmp_path, column, value):
        row = {"source": "/a", "target": "/b", "status": 301, column: value}
        code, _out, err = run_import(write_jsonl(tmp_path, [row, {"source": "/ok", "target": "/b", "status": 301}]))
        assert code == 1 and "row 1:" in err
        assert list(Redirect.objects.values_list("source", flat=True)) == ["/ok"]

    def test_a_note_keeps_its_line_breaks(self, tmp_path):
        row = {"source": "/a", "target": "/b", "status": 301, "note": "one\r\ntwo\tthree"}
        assert run_import(write_jsonl(tmp_path, [row]))[0] == 0
        assert Redirect.objects.get().note == "one\r\ntwo\tthree"

    @pytest.mark.parametrize("target", ["/x/..\\..\\admin", "/x/%2e%2e\\admin"])
    def test_backslash_dot_segments(self, tmp_path, target):
        code, _out, err = run_import(write_csv(tmp_path, [["/a", target, "301"]]))
        assert code == 1 and "'.' and '..'" in err

    @pytest.mark.parametrize("target", ["https://evil.com%2f.ok.com/", "https://évil.ok.com/"])
    def test_odd_hosts_are_refused_even_under_an_allowed_suffix(self, tmp_path, target):
        code, _out, err = run_import(write_csv(tmp_path, [["/a", target, "301"]]), "--allow-external-hosts", ".ok.com")
        assert code == 1 and not Redirect.objects.exists()

    def test_plain_subdomain_is_allowed(self, tmp_path):
        path = write_csv(tmp_path, [["/a", "https://shop.ok.com/x", "301"]])
        assert run_import(path, "--allow-external-hosts", ".ok.com")[0] == 0

    @pytest.mark.parametrize("value", [" =1+1", "\n=x", "　@x", "＝1", "' =x"])
    def test_formula_after_spaces_is_escaped_and_round_trips(self, value):
        escaped = fileformat.escape_cell(value)
        assert escaped.startswith("'") and fileformat.unescape_cell(escaped) == value

    def test_an_open_quote_cannot_pull_the_file_into_memory(self, tmp_path):
        path = tmp_path / "a.csv"
        body = b'source,target,status,note\n/a,/b,301,"open\n' + b"x,y,z\n" * 20_000
        path.write_bytes(body)
        code, _out, err = run_import(path)
        assert code == 1 and "is a quote left open" in err
        assert not Redirect.objects.exists()

    def test_long_header_error_is_short(self, tmp_path):
        names = [f"col{i}" * 20 for i in range(50)]
        code, _out, err = run_import(write_csv(tmp_path, [], [*HEADER, *names]))
        assert code == 1 and "Unknown column" in err and len(err) < 600


class TestRunsOfOneImport:
    def test_start_row_is_refused_in_replace_mode(self, tmp_path):
        path = write_csv(tmp_path, [["/a", "/b", "301"], ["/c", "/d", "301"]])
        saved("/keep")
        code, _out, err = run_import(path, "--mode", "replace", "--start-row", "2")
        assert code == 1 and "--start-row" in err
        assert Redirect.objects.filter(source="/keep").exists()
        with pytest.raises(ValueError):
            Importer(lambda: open(path, "rb"), ImportOptions(fmt="csv", mode="replace"), limits=RunLimits(start_row=2))  # noqa: SIM115

    def test_a_later_row_in_another_batch_wins(self, tmp_path):
        rows = [["/a", "/first", "301"], ["/x", "/y", "301"], ["/a", "/second", "301"]]
        code, out, err = run_import(write_csv(tmp_path, rows), "--batch-size", "1")
        assert code == 0 and "replaces an earlier row" in err and "kept" not in out
        assert Redirect.objects.get(source="/a").target == "/second"

    def test_a_rule_from_before_the_import_is_still_kept(self, tmp_path):
        saved("/a", target="/mine")
        rows = [["/x", "/y", "301"], ["/a", "/theirs", "301"]]
        code, out, _err = run_import(write_csv(tmp_path, rows), "--batch-size", "1")
        assert code == 0 and "1 kept" in out
        assert Redirect.objects.get(source="/a").target == "/mine"

    def test_work_left_beats_row_errors_and_errors_count_over_all_runs(self, tmp_path):
        rows = [["/a", "//evil", "301"], ["/b", "/c", "301"], ["/d", "/e", "301"]]
        path = write_csv(tmp_path, rows)
        code, _out, _err = run_import(path, "--batch-size", "1", "--max-seconds", "0")
        assert code == 2  # rows are left, although row 1 failed
        codes = []
        while not codes or codes[-1] == 2:
            codes.append(run_import(path, "--batch-size", "1", "--max-seconds", "0")[0])
            assert len(codes) < 10
        assert codes[-1] == 1  # the last run had no error itself; the import did
        code, out, _err = run_import(path, "--batch-size", "1")
        assert code == 1 and "Already imported" in out and "1 rows not imported" in out

    def test_a_second_copy_leaves_a_busy_import_alone(self, tmp_path):
        from django.utils import timezone

        path = write_csv(tmp_path, [[f"/p{i}", "/t", "301"] for i in range(3)])
        assert run_import(path, "--batch-size", "1", "--max-seconds", "0")[0] == 2
        job = RedirectImport.objects.get()
        assert job.slice_until is None  # released at the end of the run
        RedirectImport.objects.filter(pk=job.pk).update(slice_until=timezone.now() + timezone.timedelta(minutes=5))
        code, out, _err = run_import(path, "--batch-size", "1")
        assert code == 2 and "Another run" in out
        assert Redirect.objects.count() == 1

    def test_errors_file_collects_every_run(self, tmp_path):
        rows = [["/a", "//evil", "301"], ["/b", "/c", "301"], ["/d", "//evil2", "301"]]
        path = write_csv(tmp_path, rows)
        errors = tmp_path / "e.csv"
        while run_import(path, "--batch-size", "1", "--max-seconds", "0", "--errors", str(errors))[0] == 2:
            pass
        with errors.open(newline="") as handle:
            got = list(csv.reader(handle))
        assert got[0] == ["row", "line", "level", "message"]
        assert [row[0] for row in got[1:]] == ["1", "3"]

    def test_unreadable_row_stops_the_sweep(self, tmp_path):
        saved("/keep")
        path = tmp_path / "a.csv"
        path.write_bytes(b"source,target,status\n/keep,/x\n/b,/c,301\n")
        job = RedirectImport.objects.create(token="t" * 32, phase=RedirectImport.PHASE_SWEEP, next_row=3)
        options = ImportOptions(fmt="csv", mode="replace")
        report = Importer(lambda: open(path, "rb"), options, job=job).run()  # noqa: SIM115
        assert report.sweep == "skipped"
        assert Redirect.objects.filter(source="/keep").exists()
