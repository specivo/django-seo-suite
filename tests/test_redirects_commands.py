"""``seo_redirects check|flatten`` and the functions behind them."""

import io
import json
from unittest import mock

import pytest
from django.apps import apps as _apps
from django.core.management import call_command
from django.db.models.query import QuerySet
from django.test import override_settings

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

from seo_suite.contrib.redirects import flatten as flatten_module  # noqa: E402
from seo_suite.contrib.redirects.checker import check_redirects  # noqa: E402
from seo_suite.contrib.redirects.flatten import flatten_redirects  # noqa: E402
from seo_suite.contrib.redirects.models import Redirect  # noqa: E402

pytestmark = pytest.mark.django_db


def rule(source, target="/new/", **kwargs):
    return Redirect.objects.create(source=source, target=target, **kwargs)


def raw_rule(source, target, **kwargs):
    """A rule written the way a bulk import would, without validation (loops are possible)."""
    obj = Redirect(source=source, target=target, **kwargs)
    obj.compute_keys()
    Redirect.objects.bulk_create([obj], batch_size=500)
    return Redirect.objects.get(match_key=obj.match_key, site_scope=obj.site_scope)


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        call_command("seo_redirects", *args, stdout=out, stderr=err)
    except SystemExit as exc:
        code = exc.code
    return code, out.getvalue(), err.getvalue()


# --- check ----------------------------------------------------------------------


class TestCheck:
    def test_clean(self):
        rule("/a", target="/b")
        code, out, _err = run("check")
        assert code == 0
        assert "1 rules: 0 errors, 0 warnings" in out

    def test_nothing_to_check(self):
        assert run("check")[0] == 0

    def test_chain_is_a_warning(self):
        rule("/a", target="/b")
        rule("/b", target="/c")
        code, out, _err = run("check")
        assert code == 0
        assert "chain" in out
        assert run("check", "--fail-on-warning")[0] == 1

    def test_loop_is_an_error(self):
        a = raw_rule("/a", "/b")
        b = raw_rule("/b", "/c")
        c = raw_rule("/c", "/a")
        code, out, _err = run("check", "--format", "json")
        assert code == 1
        payload = json.loads(out)
        assert payload["errors"][0]["rules"] == sorted([a.pk, b.pk, c.pk])
        assert payload["partial"] is False

    def test_self_redirect_is_an_error(self):
        raw_rule("/a", "/a/")
        report = check_redirects()
        assert "itself" in report.errors[0].message

    def test_loop_only_on_one_site(self):
        raw_rule("/a", "/b")
        raw_rule("/b", "/a", site_id=2)
        raw_rule("/b", "/end")
        report = check_redirects()
        assert len(report.errors) == 1
        assert check_redirects(site=3).errors == []
        assert len(check_redirects(site=2).errors) == 1

    def test_loop_only_in_one_language(self):
        raw_rule("/a", "/b", language="en")
        raw_rule("/b", "/a", language="en")
        raw_rule("/a", "/x", language="ru")
        report = check_redirects()
        assert len(report.errors) == 1

    def test_bad_stored_data(self):
        r = rule("/a")
        # written around save() and the manager, as raw SQL or another tool would
        QuerySet.update(Redirect.objects.filter(pk=r.pk), source="/A/", target="javascript:x")
        regex = rule(r"/r/(.*)", target=r"/n/\1", match_type="regex")
        QuerySet.update(Redirect.objects.filter(pk=regex.pk), source=r"/(a+)+")
        report = check_redirects()
        assert {f.rule_ids[0] for f in report.errors} == {r.pk, regex.pk}

    def test_regex_catches_an_exact_target(self):
        rule("/a", target="/old/page")
        rule(r"/old/(.*)", target=r"/new/\1", match_type="regex")
        report = check_redirects()
        assert any("caught by regex rule" in f.message for f in report.warnings)
        assert check_redirects(regex=False).warnings == []

    def test_regex_redirecting_to_itself(self):
        raw_rule(r"/old/.*", "/old/x", match_type="regex")
        assert check_redirects().errors

    def test_max_seconds_partial(self):
        rule("/a", target="/old/page")
        rule(r"/old/(.*)", target=r"/new/\1", match_type="regex")
        with mock.patch("seo_suite.contrib.redirects.checker._Budget.spent", return_value=True):
            code, out, _err = run("check", "--max-seconds", "1")
        assert code == 2
        assert "partial" in out

    def test_bad_max_seconds(self):
        with pytest.raises(Exception):  # noqa: B017 - argparse error
            call_command("seo_redirects", "check", "--max-seconds", "0", stderr=io.StringIO())


# --- flatten --------------------------------------------------------------------


class TestFlatten:
    def test_nothing_to_do(self):
        code, out, _err = run("flatten")
        assert code == 0
        assert "0 rules examined, 0 changed" in out

    def test_flattens_a_chain(self):
        a = rule("/a", target="/b")
        b = rule("/b", target="/c")
        rule("/c", target="https://example.com/end")
        code, out, _err = run("flatten")
        assert code == 0
        a.refresh_from_db()
        b.refresh_from_db()
        assert a.target == "https://example.com/end"
        assert b.target == "https://example.com/end"
        assert a.target_key == ""

    def test_idempotent(self):
        rule("/a", target="/b")
        rule("/b", target="/c")
        assert flatten_redirects().changed == 1
        assert flatten_redirects().changed == 0

    def test_dry_run_changes_nothing(self):
        a = rule("/a", target="/b")
        rule("/b", target="/c")
        code, _out, err = run("flatten", "--dry-run")
        assert code == 0
        assert "/b -> /c" in err
        a.refresh_from_db()
        assert a.target == "/b"

    def test_never_creates_a_self_redirect(self):
        a = raw_rule("/a", "/b")
        raw_rule("/b", "/a")
        report = flatten_redirects()
        a.refresh_from_db()
        assert a.target == "/b"
        assert a.pk in report.loops

    def test_long_loop_left_alone(self):
        raw_rule("/start", "/l0")
        for i in range(3):
            raw_rule(f"/l{i}", f"/l{(i + 1) % 3}")
        report = flatten_redirects()
        assert Redirect.objects.get(source="/start").target == "/l0"
        assert report.loops

    def test_all_sites_rule_not_flattened_through_a_site_rule(self):
        a = rule("/a", target="/b")
        rule("/b", target="/c")
        rule("/b", target="/d", site_id=2)
        flatten_redirects()
        a.refresh_from_db()
        assert a.target == "/b"

    def test_site_rule_flattened_through_its_own_site(self):
        a = rule("/a", target="/b", site_id=2)
        rule("/b", target="/c")
        rule("/b", target="/d", site_id=2)
        flatten_redirects()
        a.refresh_from_db()
        assert a.target == "/d"

    def test_all_languages_rule_not_flattened_through_a_language_rule(self):
        a = rule("/a", target="/b")
        rule("/b", target="/c", language="en")
        flatten_redirects()
        a.refresh_from_db()
        assert a.target == "/b"

    def test_query_string_kept_only_when_safe(self):
        a = rule("/a", target="/b", keep_query=True)
        rule("/b", target="/c", keep_query=False)
        flatten_redirects()
        a.refresh_from_db()
        assert a.target == "/b"

    def test_stops_at_gone(self):
        a = rule("/a", target="/b")
        rule("/b", target="", status=410)
        flatten_redirects()
        a.refresh_from_db()
        assert a.target == "/b"

    def test_auto_only(self):
        manual = rule("/a", target="/b")
        auto = rule("/x", target="/b", auto_created=True)
        rule("/b", target="/c")
        flatten_redirects(auto_only=True)
        manual.refresh_from_db()
        auto.refresh_from_db()
        assert (manual.target, auto.target) == ("/b", "/c")

    def test_max_seconds_stops_with_exit_2(self):
        for i in range(5):
            rule(f"/a{i}", target="/b")
        rule("/b", target="/c")
        with mock.patch.object(flatten_module.time, "monotonic", side_effect=[0.0, 100.0, 200.0, 300.0]):
            code, out, _err = run("flatten", "--batch-size", "2", "--max-seconds", "1")
        assert code == 2
        assert "run again" in out
        assert Redirect.objects.filter(target="/c").count() == 3  # two of /a* plus /b itself
        assert run("flatten")[0] == 0
        assert Redirect.objects.filter(target="/c").count() == 6

    def test_killed_run_then_rerun(self):
        for i in range(6):
            rule(f"/a{i}", target="/b")
        rule("/b", target="/c")
        real_apply = flatten_module._Flattener.apply
        calls = {"n": 0}

        def die_on_second_batch(self, rows):
            calls["n"] += 1
            if calls["n"] == 2:
                raise KeyboardInterrupt
            return real_apply(self, rows)

        with mock.patch.object(flatten_module._Flattener, "apply", die_on_second_batch):
            with pytest.raises(KeyboardInterrupt):
                flatten_redirects(batch_size=2)
        assert Redirect.objects.filter(target="/c").count() == 3  # first batch committed
        flatten_redirects(batch_size=2)
        assert Redirect.objects.filter(target="/c").count() == 7

    def test_overlapping_runs(self):
        a = rule("/a", target="/b")
        rule("/b", target="/c")
        # Another run (or an editor) changes the row between our read and our write.
        real_apply = flatten_module._Flattener.apply

        def edited_meanwhile(self, rows):
            Redirect.objects.filter(pk=a.pk).update(target="/edited")
            return real_apply(self, rows)

        with mock.patch.object(flatten_module._Flattener, "apply", edited_meanwhile):
            report = flatten_redirects()
        assert report.changed == 0
        a.refresh_from_db()
        assert a.target == "/edited"

    def test_invalidates_the_cache(self, django_capture_on_commit_callbacks):
        from seo_suite.cache import redirects_generation

        rule("/a", target="/b")
        rule("/b", target="/c")
        with override_settings(SEO_SUITE={"CACHE_TTL": 60}):
            before = redirects_generation()
            with django_capture_on_commit_callbacks(execute=True):
                flatten_redirects()
            assert redirects_generation() > before

    def test_bad_batch_size(self):
        from django.core.management import CommandError

        with pytest.raises(CommandError):
            call_command("seo_redirects", "flatten", "--batch-size", "0", stdout=io.StringIO())
