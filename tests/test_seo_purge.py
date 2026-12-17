"""The ``seo_purge`` management command and the bounded admin purge actions."""

import io
import logging
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from django.contrib import admin
from django.contrib.auth.models import Permission, User
from django.core.management import call_command, load_command_class
from django.core.management.base import CommandError
from django.db import OperationalError, connection
from django.test import RequestFactory, override_settings
from django.urls import path
from django.utils import timezone

from seo_suite import maintenance
from seo_suite.admin_actions import REMAINING_COUNT_CAP, PurgeActionsMixin
from seo_suite.maintenance import PurgeTarget, purge_registry
from seo_suite.management.commands import seo_purge
from tests.testapp.models import Author, PerfRecord, Post, PurgeEvent

pytestmark = pytest.mark.django_db(transaction=True)


def make_records(count, *, age_days):
    seen = timezone.now() - timedelta(days=age_days)
    PerfRecord.objects.bulk_create(
        [PerfRecord(path=f"/p{i}/", path_hash=f"{i:064d}", first_seen=seen, last_seen=seen) for i in range(count)]
    )


@pytest.fixture
def log_target():
    return purge_registry.register(
        PurgeTarget("log", PerfRecord, age_field="last_seen", retention=30, row_cap=1000, description="test log")
    )


@pytest.fixture
def events_target():
    return purge_registry.register(PurgeTarget("events", PurgeEvent, age_field="day"))


def run(*args):
    """Call the command; return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    command = load_command_class("seo_suite", "seo_purge")
    call_command(command, *args, "--sleep", "0", stdout=out, stderr=err)
    return command.exit_code, out.getvalue(), err.getvalue()


def run_from_argv(*args):
    """Run as ``manage.py seo_purge ...`` does; return the process exit code."""
    command = load_command_class("seo_suite", "seo_purge")
    command.stdout = io.StringIO()
    command.stderr = io.StringIO()
    try:
        command.run_from_argv(["manage.py", "seo_purge", *args])
    except SystemExit as exc:
        return exc.code
    return 0


class TestModes:
    def test_all_with_no_input(self, log_target):
        make_records(7, age_days=1)
        code, out, err = run("log", "--all", "--no-input", "--batch-size", "3")
        assert code == 0
        assert out.startswith("log: deleted 7 rows in 3 batches")
        assert PerfRecord.objects.count() == 0

    def test_older_than(self, log_target):
        make_records(4, age_days=40)
        make_records(3, age_days=5)
        code, out, _ = run("log", "--older-than", "30")
        assert code == 0
        assert "deleted 4 rows" in out
        assert PerfRecord.objects.count() == 3

    def test_older_than_needs_an_age_field(self):
        purge_registry.register(PurgeTarget("noage", PerfRecord))
        with pytest.raises(CommandError, match="no age field"):
            run("noage", "--older-than", "3")

    def test_dry_run_deletes_nothing(self, log_target):
        make_records(5, age_days=40)
        code, out, _ = run("log", "--all", "--dry-run")
        assert code == 0
        assert "would delete 5 rows" in out
        assert PerfRecord.objects.count() == 5

    def test_quiet_when_idle(self, log_target):
        code, out, err = run("log", "--older-than", "30")
        assert (code, out, err) == (0, "log: nothing to purge.\n", "")

    def test_verbosity_zero_is_silent(self, log_target):
        make_records(2, age_days=40)
        code, out, err = run("log", "--all", "--no-input", "--verbosity", "0")
        assert (code, out, err) == (0, "", "")
        assert PerfRecord.objects.count() == 0

    def test_progress_on_stderr_at_verbosity_two(self, log_target, monkeypatch):
        monkeypatch.setattr(seo_purge, "PROGRESS_INTERVAL", 0)
        make_records(4, age_days=40)
        _, out, err = run("log", "--all", "--no-input", "--batch-size", "2", "--verbosity", "2")
        assert "so far" in err and "so far" not in out
        assert "deleted 4 rows" in out

    def test_list(self, log_target, events_target):
        make_records(2, age_days=1)
        _, out, _ = run("--list")
        # the 404 log's, the imports' and the IndexNow queue's own targets are registered when their apps are installed
        assert [
            line for line in out.splitlines() if not line.startswith(("notfound:", "imports:", "indexnow:"))
        ] == [
            "events: 0 rows, retention off",
            "log: 2 rows, keep 30 days, row cap 1,000, test log",
        ]

    def test_list_with_no_targets(self):
        purge_registry.clear()
        assert run("--list")[1] == "No purge targets are registered.\n"


class TestRetention:
    def test_purges_each_target_by_its_own_setting(self, log_target, events_target):
        purge_registry.register(PurgeTarget("events", PurgeEvent, age_field="day", retention="EVENT_DAYS"))
        make_records(3, age_days=40)
        make_records(2, age_days=1)
        today = timezone.localdate()
        PurgeEvent.objects.create(day=today - timedelta(days=20))
        PurgeEvent.objects.create(day=today)
        with override_settings(SEO_SUITE={"EVENT_DAYS": 10}):
            code, out, _ = run("--retention")
        assert code == 0
        assert PerfRecord.objects.count() == 2
        assert list(PurgeEvent.objects.values_list("day", flat=True)) == [today]
        assert "events: deleted 1 rows" in out and "log: deleted 3 rows" in out

    def test_retention_off_is_skipped(self, events_target):
        PurgeEvent.objects.create(day=timezone.localdate() - timedelta(days=999))
        code, out, err = run("--retention", "--verbosity", "2")
        assert code == 0
        assert out == "Nothing to purge.\n"
        assert "events: retention off, skipped." in err
        assert PurgeEvent.objects.count() == 1

    def test_idle_is_one_line(self, log_target, events_target):
        assert run("--retention") == (0, "Nothing to purge.\n", "")


class TestConfirmation:
    def test_yes(self, log_target, monkeypatch):
        make_records(2, age_days=1)
        monkeypatch.setattr("builtins.input", lambda prompt: "yes")
        assert run("log", "--all")[0] == 0
        assert PerfRecord.objects.count() == 0

    def test_anything_else_cancels(self, log_target, monkeypatch):
        make_records(2, age_days=1)
        monkeypatch.setattr("builtins.input", lambda prompt: "y")
        assert run("log", "--all")[1] == "Purge cancelled.\n"
        assert PerfRecord.objects.count() == 2

    def test_no_terminal_fails(self, log_target, monkeypatch):
        def no_stdin(prompt):
            raise EOFError

        monkeypatch.setattr("builtins.input", no_stdin)
        with pytest.raises(CommandError, match="--no-input"):
            run("log", "--all")


class TestExitCodes:
    def test_done_is_zero(self, log_target):
        make_records(3, age_days=1)
        assert run_from_argv("log", "--all", "--no-input", "--sleep", "0") == 0

    def test_work_left_is_two_and_a_rerun_finishes(self, log_target):
        make_records(6, age_days=1)
        assert run_from_argv("log", "--all", "--no-input", "--batch-size", "2", "--max-seconds", "0") == 2
        assert PerfRecord.objects.count() == 4
        assert run_from_argv("log", "--all", "--no-input", "--sleep", "0") == 0
        assert PerfRecord.objects.count() == 0

    def test_retention_work_left_is_two(self, log_target):
        make_records(6, age_days=40)
        assert run_from_argv("--retention", "--batch-size", "2", "--max-seconds", "0") == 2

    @pytest.mark.parametrize(
        "args",
        [
            (),
            ("log",),
            ("--all", "--no-input"),
            ("missing", "--all", "--no-input"),
            ("log", "--list"),
            ("log", "--retention"),
            ("log", "--all", "--older-than", "3"),
            ("log", "--older-than", "-1"),
            ("log", "--older-than", "0"),
            ("log", "--all", "--batch-size", "0"),
            ("log", "--all", "--sleep", "x"),
            ("log", "--all", "--max-seconds", "-5"),
            ("--bogus",),
        ],
    )
    def test_usage_errors_are_one_never_two(self, log_target, args):
        # Cron users may ignore 2 ("work left"), so a broken cron line must not exit with 2.
        assert run_from_argv(*args) == 1

    def test_retention_failing_target_does_not_stop_the_others(self, log_target, caplog):
        purge_registry.register(PurgeTarget("abroken", PerfRecord, age_field="last_seen", retention=lambda: 1 / 0))
        make_records(3, age_days=40)
        assert run_from_argv("--retention", "--sleep", "0") == 1
        assert PerfRecord.objects.count() == 0
        assert "seo_purge: target abroken failed" in caplog.text

    def test_retention_skips_targets_after_the_deadline(self, log_target):
        purge_registry.register(PurgeTarget("alog", PerfRecord, age_field="last_seen", retention=30))
        make_records(6, age_days=40)
        # The first target uses up --max-seconds 0 with one batch; the second is not started.
        code, out, _ = run("--retention", "--batch-size", "2", "--max-seconds", "0")
        assert code == 2
        assert out.splitlines()[0].startswith("alog: deleted 2 rows")
        assert len(out.splitlines()) == 1

    def test_exit_code_from_a_real_process(self):
        # Guards the parser override against changes in Django's CommandParser.
        completed = subprocess.run(
            [sys.executable, "-m", "django", "seo_purge", "log", "--older-than", "0"],
            cwd=Path(__file__).resolve().parent.parent,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.settings_test"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 1
        assert "--older-than" in completed.stderr

    def test_database_error_is_one_and_logged(self, log_target, monkeypatch, caplog):
        make_records(2, age_days=1)
        monkeypatch.setattr(maintenance, "RETRY_PAUSES", ())

        def broken(queryset, using):
            raise OperationalError("disk I/O error")

        monkeypatch.setattr(maintenance, "_raw_delete", broken)
        assert run_from_argv("log", "--all", "--no-input") == 1
        assert "purging log failed" in caplog.text

    def test_refuses_an_unusable_target(self):
        purge_registry.register(PurgeTarget("bad", PerfRecord.objects.all()[:3]))
        with pytest.raises(CommandError, match="sliced"):
            run("bad", "--all", "--no-input")


# --------------------------------------------------------------------------- admin


class LogAdmin(PurgeActionsMixin, admin.ModelAdmin):
    purge_target = "log"


@pytest.fixture
def model_admin():
    site = admin.AdminSite(name="purge_test")
    return LogAdmin(PerfRecord, site)


@pytest.fixture
def staff_request():
    user = User.objects.create_user("editor", is_staff=True)
    user.user_permissions.add(Permission.objects.get(codename="delete_perfrecord"))
    request = RequestFactory().post("/admin/testapp/perfrecord/")
    request.user = User.objects.get(pk=user.pk)
    return request


@pytest.fixture
def notes(model_admin, monkeypatch):
    collected = []
    monkeypatch.setattr(
        model_admin, "message_user", lambda request, message, level=None, **kw: collected.append(message)
    )
    return collected


class TestAdminActions:
    def test_actions_offered_with_delete_permission(self, model_admin, staff_request):
        actions = model_admin.get_actions(staff_request)
        assert {"purge_old_entries", "purge_selected_in_batches"} <= set(actions)

    def test_action_choices_give_no_deprecation_warning(self, model_admin, staff_request):
        """Django 6.1 deprecates a ``get_actions()`` override without ``action_location``."""
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            names = {name for name, _label in model_admin.get_action_choices(staff_request)}
        assert {"purge_old_entries", "purge_selected_in_batches"} <= names

    def test_not_offered_on_the_change_form(self, model_admin, staff_request):
        import django

        if django.VERSION < (6, 1):
            pytest.skip("actions on the change form are new in Django 6.1")
        from django.contrib.admin import ActionLocation

        actions = model_admin.get_actions(staff_request, action_location=ActionLocation.CHANGE_FORM)
        assert not {"purge_old_entries", "purge_selected_in_batches"} & set(actions)

    def test_not_offered_without_delete_permission(self, model_admin):
        request = RequestFactory().get("/")
        request.user = User.objects.create_user("viewer", is_staff=True)
        assert "purge_old_entries" not in model_admin.get_actions(request)

    def test_purge_old_entries_by_retention(self, model_admin, staff_request, notes, log_target):
        make_records(4, age_days=40)
        make_records(2, age_days=1)
        model_admin.purge_old_entries(staff_request, PerfRecord.objects.none())
        assert PerfRecord.objects.count() == 2
        assert notes[-1].startswith("Deleted 4 entries in")
        assert notes[-1].endswith("Nothing is left to purge.")

    def test_one_slice_then_reports_what_is_left(self, model_admin, staff_request, notes, log_target):
        make_records(6, age_days=40)
        purge_registry.register(PurgeTarget("log", PerfRecord, age_field="last_seen", retention=30, batch_size=2))
        with override_settings(SEO_SUITE={"PURGE_ADMIN_MAX_SECONDS": 0.000001, "PURGE_SLEEP": 0}):
            model_admin.purge_old_entries(staff_request, PerfRecord.objects.none())
        assert PerfRecord.objects.count() == 4
        assert notes[-1].endswith("Entries left: 4. Run the action again.")

    def test_remaining_count_is_capped(self, model_admin, notes, monkeypatch):
        monkeypatch.setattr("seo_suite.admin_actions.REMAINING_COUNT_CAP", 3)
        result = maintenance.PurgeResult(deleted=1, batches=1, done=False)
        make_records(5, age_days=1)
        assert model_admin._describe(result, PerfRecord.objects.all()).endswith(
            "Entries left: more than 3. Run the action again."
        )
        assert REMAINING_COUNT_CAP == 10_000

    def test_retention_off(self, model_admin, staff_request, notes):
        purge_registry.register(PurgeTarget("log", PerfRecord, age_field="last_seen"))
        make_records(2, age_days=400)
        model_admin.purge_old_entries(staff_request, PerfRecord.objects.none())
        assert PerfRecord.objects.count() == 2
        assert "Retention is off for log" in notes[-1]

    def test_unknown_target(self, model_admin, staff_request, notes):
        purge_registry.unregister("log")
        model_admin.purge_old_entries(staff_request, PerfRecord.objects.none())
        assert "No purge target is registered" in notes[-1]

    def test_purge_selected_in_batches(self, model_admin, staff_request, notes):
        make_records(5, age_days=1)
        keep = PerfRecord.objects.order_by("pk").first()
        with override_settings(SEO_SUITE={"PURGE_SLEEP": 0}):
            model_admin.purge_selected_in_batches(staff_request, PerfRecord.objects.exclude(pk=keep.pk))
        assert list(PerfRecord.objects.values_list("pk", flat=True)) == [keep.pk]
        assert notes[-1].startswith("Deleted 4 entries")

    def test_selection_across_a_relation_is_deleted_by_keys(self, model_admin, staff_request, notes):
        # A changelist search across a to-many relation makes the queryset distinct().
        make_records(3, age_days=1)
        keep = PerfRecord.objects.order_by("pk").first()
        with override_settings(SEO_SUITE={"PURGE_SLEEP": 0}):
            model_admin.purge_selected_in_batches(staff_request, PerfRecord.objects.exclude(pk=keep.pk).distinct())
        assert list(PerfRecord.objects.values_list("pk", flat=True)) == [keep.pk]
        assert notes[-1].startswith("Deleted 2 entries")

    def test_join_in_the_selection(self, staff_request):
        author = Author.objects.create(name="a")
        Post.objects.create(title="t", author=author)
        Post.objects.create(title="u", author=Author.objects.create(name="b"))
        post_admin = PostAdmin(Post, admin.AdminSite(name="posts"))
        collected = []
        post_admin.message_user = lambda request, message, level=None, **kw: collected.append(message)
        post_admin.purge_selected_in_batches(staff_request, Post.objects.filter(author__name="a"))
        assert list(Post.objects.values_list("title", flat=True)) == ["u"]

    def test_too_large_a_selection_across_a_relation(self, model_admin, staff_request, notes, monkeypatch):
        monkeypatch.setattr("seo_suite.admin_actions.SELECTION_KEYS_CAP", 2)
        make_records(3, age_days=1)
        model_admin.purge_selected_in_batches(staff_request, PerfRecord.objects.distinct())
        assert PerfRecord.objects.count() == 3
        assert "more than 2 entries" in notes[-1]

    def test_misconfigured_target_is_a_message(self, model_admin, staff_request, notes, caplog):
        purge_registry.register(PurgeTarget("log", PerfRecord, age_field="last_seen", retention=lambda: 1 / 0))
        model_admin.purge_old_entries(staff_request, PerfRecord.objects.none())
        assert "misconfigured" in notes[-1]
        assert "purge target log is misconfigured" in caplog.text

    def test_success_is_logged(self, model_admin, staff_request, notes, log_target, caplog):
        caplog.set_level(logging.INFO, logger="seo_suite")
        make_records(2, age_days=40)
        model_admin.purge_old_entries(staff_request, PerfRecord.objects.none())
        assert "Admin purge of testapp.PerfRecord by editor: 2 rows deleted" in caplog.text

    def test_database_error_is_a_message_not_a_500(self, model_admin, staff_request, notes, monkeypatch, caplog):
        make_records(2, age_days=1)
        monkeypatch.setattr(maintenance, "RETRY_PAUSES", ())

        def broken(queryset, using):
            raise OperationalError("disk I/O error")

        monkeypatch.setattr(maintenance, "_raw_delete", broken)
        model_admin.purge_selected_in_batches(staff_request, PerfRecord.objects.all())
        assert notes[-1].startswith("The purge failed")
        assert "Admin purge of testapp.PerfRecord failed" in caplog.text

    @override_settings(ROOT_URLCONF=__name__)
    def test_through_the_changelist(self, client, log_target):
        client.force_login(User.objects.create_superuser("root", password="pw"))
        make_records(3, age_days=40)
        pk = PerfRecord.objects.first().pk
        response = client.post(
            "/purge-admin/testapp/perfrecord/",
            {"action": "purge_old_entries", "_selected_action": [pk], "index": 0},
            follow=True,
        )
        assert response.status_code == 200
        assert PerfRecord.objects.count() == 0
        assert "Nothing is left to purge." in response.content.decode()

    @override_settings(ROOT_URLCONF=__name__)
    def test_atomic_requests_is_a_message(self, client, log_target, monkeypatch):
        monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
        client.force_login(User.objects.create_superuser("root", password="pw"))
        make_records(2, age_days=40)
        response = client.post(
            "/purge-admin/testapp/perfrecord/",
            {"action": "purge_old_entries", "_selected_action": [PerfRecord.objects.first().pk], "index": 0},
            follow=True,
        )
        assert response.status_code == 200
        assert PerfRecord.objects.count() == 2
        assert "Cannot purge these entries" in response.content.decode()


class PostAdmin(PurgeActionsMixin, admin.ModelAdmin):
    purge_target = "posts"


# An admin site of its own, so the project's admin URLs are not changed.
purge_admin_site = admin.AdminSite(name="purge_admin")
purge_admin_site.register(PerfRecord, LogAdmin)
urlpatterns = [path("purge-admin/", purge_admin_site.urls)]
