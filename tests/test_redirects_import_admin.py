"""Import and export of redirect rules in the admin (F09): streaming export, chunked import, permissions."""

import csv
import io
from unittest import mock

import pytest
from django.apps import apps as _apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

from seo_suite.contrib.redirects import admin_transfer, imports  # noqa: E402
from seo_suite.contrib.redirects.models import Redirect, RedirectImport  # noqa: E402

pytestmark = pytest.mark.django_db

ADMIN = "/admin/seo_suite_redirects/redirect/"


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "media")


def make_client(django_user_model, name, codenames):
    from django.contrib.auth.models import Permission

    user = django_user_model.objects.create_user(name, f"{name}@example.com", "pw", is_staff=True)
    for codename in codenames:
        user.user_permissions.add(Permission.objects.get(codename=codename))
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def superuser_client(django_user_model):
    user = django_user_model.objects.create_superuser("admin", "admin@example.com", "pw")
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def editor_client(django_user_model):
    return make_client(django_user_model, "editor", ("view_redirect", "add_redirect", "change_redirect"))


def csv_upload(rows, header=("source", "target", "status"), name="rules.csv"):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows(rows)
    return SimpleUploadedFile(name, out.getvalue().encode(), content_type="text/csv")


def upload(client, file, **fields):
    data = {"file": file, "format": "", "mode": "merge", **fields}
    return client.post(f"{ADMIN}import/", data)


def stored_files():
    from pathlib import Path

    from django.conf import settings

    folder = Path(settings.MEDIA_ROOT) / imports.UPLOAD_DIR
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


def streamed(response) -> str:
    return b"".join(response.streaming_content).decode()


# --- export ------------------------------------------------------------------------------


class TestExport:
    def test_changelist_shows_the_buttons(self, superuser_client):
        content = superuser_client.get(ADMIN).content.decode()
        assert f"{ADMIN}import/" in content
        assert f"{ADMIN}export/?format=csv" in content

    def test_view_only_user_sees_no_import_button(self, django_user_model):
        client = make_client(django_user_model, "viewer", ("view_redirect",))
        content = client.get(ADMIN).content.decode()
        assert f"{ADMIN}import/" not in content
        assert f"{ADMIN}export/?format=csv" in content

    def test_export_button_streams_every_rule(self, superuser_client):
        Redirect.objects.create(source="/a", target="/b", note="=cmd|' /C calc'!A0")
        response = superuser_client.get(f"{ADMIN}export/?format=csv")
        assert response.streaming
        assert response["Content-Disposition"].startswith("attachment;")
        body = streamed(response)
        assert "/a,/b,301" in body
        assert ",'=cmd" in body

    def test_export_jsonl(self, superuser_client):
        Redirect.objects.create(source="/a", target="/b")
        body = streamed(superuser_client.get(f"{ADMIN}export/?format=jsonl"))
        assert body.splitlines()[0].startswith('{"format": "django-seo-suite"')

    def test_export_action_exports_the_selection(self, superuser_client):
        first = Redirect.objects.create(source="/a", target="/b")
        Redirect.objects.create(source="/c", target="/d")
        response = superuser_client.post(ADMIN, {"action": "export_csv", "_selected_action": [first.pk]})
        body = streamed(response)
        assert "/a,/b" in body and "/c,/d" not in body

    def test_export_needs_a_permission(self, django_user_model):
        client = make_client(django_user_model, "nobody", ())
        assert client.get(f"{ADMIN}export/?format=csv").status_code in (302, 403, 404)


# --- import --------------------------------------------------------------------------------


class TestImport:
    def test_form(self, editor_client):
        response = editor_client.get(f"{ADMIN}import/")
        assert response.status_code == 200
        assert b"Dry run" in response.content

    def test_dry_run_changes_nothing(self, editor_client):
        response = upload(editor_client, csv_upload([["/a", "/b", "301"]]), dry_run="on")
        assert response.status_code == 200
        assert b"Dry run" in response.content
        assert not Redirect.objects.exists()
        job = RedirectImport.objects.get()
        assert job.finished and job.counts["created"] == 1
        assert stored_files() == []

    def test_import_finishes_and_removes_the_upload(self, editor_client):
        response = upload(editor_client, csv_upload([["/a", "/b", "301"], ["/c", "//evil", "301"]]))
        assert response.status_code == 200
        assert Redirect.objects.get().source == "/a"
        assert b"The import is finished." in response.content
        assert b"row 2:" in response.content
        assert stored_files() == []

    def test_imported_rules_belong_to_the_file(self, editor_client):
        Redirect.objects.create(source="/a", target="/mine")
        upload(editor_client, csv_upload([["/a", "/theirs", "301"]]))
        assert Redirect.objects.get().target == "/mine"
        upload(editor_client, csv_upload([["/a", "/theirs", "301"]]), overwrite="on")
        assert Redirect.objects.get().target == "/theirs"

    def test_chunked_import_continues(self, editor_client):
        rows = [[f"/p{i}", f"/t{i}", "301"] for i in range(1200)]
        with mock.patch.object(admin_transfer, "SLICE_SECONDS", 0):
            response = upload(editor_client, csv_upload(rows))
            job = RedirectImport.objects.get()
            assert not job.finished and job.next_row == 501
            assert b'http-equiv="refresh"' in response.content
            assert len(stored_files()) == 1
            editor_client.post(f"{ADMIN}import/{job.token}/")  # the Continue button
            job.refresh_from_db()
            assert job.next_row == 1001
            editor_client.get(f"{ADMIN}import/{job.token}/?continue=1")  # the meta refresh
        job.refresh_from_db()
        assert job.finished
        assert Redirect.objects.count() == 1200
        assert stored_files() == []

    def test_progress_page_without_continue_does_nothing(self, editor_client):
        rows = [[f"/p{i}", "/t", "301"] for i in range(600)]
        with mock.patch.object(admin_transfer, "SLICE_SECONDS", 0):
            upload(editor_client, csv_upload(rows))
        job = RedirectImport.objects.get()
        editor_client.get(f"{ADMIN}import/{job.token}/")
        job.refresh_from_db()
        assert job.next_row == 501

    def test_cancel(self, editor_client):
        rows = [[f"/p{i}", "/t", "301"] for i in range(600)]
        with mock.patch.object(admin_transfer, "SLICE_SECONDS", 0):
            upload(editor_client, csv_upload(rows))
        job = RedirectImport.objects.get()
        response = editor_client.post(f"{ADMIN}import/{job.token}/cancel/")
        assert response.status_code == 302
        assert not RedirectImport.objects.exists()
        assert stored_files() == []
        assert Redirect.objects.count() == 500  # committed batches stay

    def test_cancel_needs_post(self, editor_client):
        upload(editor_client, csv_upload([["/a", "/b", "301"]]))
        job = RedirectImport.objects.get()
        assert editor_client.get(f"{ADMIN}import/{job.token}/cancel/").status_code == 405

    def test_problems_as_csv_are_escaped(self, editor_client):
        upload(editor_client, csv_upload([["/a", "/b", "999"], ["=1+1", "//x", "301"]]))
        job = RedirectImport.objects.get()
        body = streamed(editor_client.get(f"{ADMIN}import/{job.token}/errors.csv"))
        rows = list(csv.reader(io.StringIO(body)))
        assert rows[0] == ["row", "line", "level", "message"]
        assert len(rows) == 3
        assert all(not cell.startswith(("=", "+", "-", "@")) for row in rows for cell in row)

    def test_problem_csv_neutralises_formulas(self):
        from seo_suite.contrib.redirects.importer import iter_problems_csv

        body = "".join(iter_problems_csv([{"row": 1, "line": 2, "level": "error", "message": "=HYPERLINK(1)"}]))
        assert list(csv.reader(io.StringIO(body)))[1][3] == "'=HYPERLINK(1)"

    def test_bad_header_is_refused_before_anything_is_stored(self, editor_client):
        response = upload(editor_client, csv_upload([["/a", "/b"]], header=("source", "target")))
        assert response.status_code == 200
        assert b"Missing required" in response.content
        assert not RedirectImport.objects.exists()
        assert stored_files() == []

    def test_not_utf8_is_refused(self, editor_client):
        file = SimpleUploadedFile("rules.csv", b"source,target,status\n/\xff,/b,301\n")
        assert b"not UTF-8" in upload(editor_client, file).content
        assert not RedirectImport.objects.exists()

    def test_size_cap(self, editor_client):
        with mock.patch.object(imports, "MAX_UPLOAD_BYTES", 10):
            response = upload(editor_client, csv_upload([["/a", "/b", "301"]]))
        assert b"larger than" in response.content
        assert not RedirectImport.objects.exists()

    def test_unknown_format(self, editor_client):
        response = upload(editor_client, csv_upload([["/a", "/b", "301"]], name="rules.txt"))
        assert b"Choose the format" in response.content

    def test_external_hosts(self, editor_client):
        rows = [["/a", "https://shop.example/x", "301"]]
        upload(editor_client, csv_upload(rows))
        assert not Redirect.objects.exists()
        upload(editor_client, csv_upload(rows, name="again.csv"), allowed_hosts="shop.example")
        assert Redirect.objects.get().target == "https://shop.example/x"

    def test_uploaded_values_are_escaped_in_the_page(self, editor_client):
        response = upload(editor_client, csv_upload([["/a", "<script>alert(1)</script>", "301"]]))
        assert b"<script>alert(1)" not in response.content


class TestPermissions:
    def test_view_only_user_cannot_import(self, django_user_model):
        client = make_client(django_user_model, "viewer", ("view_redirect",))
        assert client.get(f"{ADMIN}import/").status_code == 404
        assert upload(client, csv_upload([["/a", "/b", "301"]])).status_code == 404
        assert not Redirect.objects.exists()

    def test_replace_needs_delete(self, editor_client):
        response = upload(editor_client, csv_upload([["/a", "/b", "301"]]), mode="replace")
        assert b"permission to delete" in response.content
        assert not RedirectImport.objects.exists()

    def test_replace_with_delete(self, django_user_model):
        client = make_client(
            django_user_model, "deleter", ("view_redirect", "add_redirect", "change_redirect", "delete_redirect")
        )
        Redirect.objects.create(source="/gone", target="/x")
        upload(client, csv_upload([["/a", "/b", "301"]]), mode="replace")
        assert list(Redirect.objects.values_list("source", flat=True)) == ["/a"]

    def test_regex_rows_need_the_regex_permission(self, editor_client):
        rows = [[r"/n/(\d+)", r"/news/\1", "301", "regex"], ["/a", "/b", "301", "exact"]]
        upload(editor_client, csv_upload(rows, header=("source", "target", "status", "match_type")))
        assert list(Redirect.objects.values_list("source", flat=True)) == ["/a"]

    def test_regex_rows_with_the_permission(self, superuser_client):
        rows = [[r"/n/(\d+)", r"/news/\1", "301", "regex"]]
        upload(superuser_client, csv_upload(rows, header=("source", "target", "status", "match_type")))
        assert Redirect.objects.get().match_type == "regex"

    def test_another_user_cannot_see_or_continue_an_import(self, editor_client, django_user_model):
        rows = [[f"/p{i}", "/t", "301"] for i in range(600)]
        with mock.patch.object(admin_transfer, "SLICE_SECONDS", 0):
            upload(editor_client, csv_upload(rows))
        job = RedirectImport.objects.get()
        other = make_client(django_user_model, "other", ("view_redirect", "add_redirect", "change_redirect"))
        for url in (f"{ADMIN}import/{job.token}/?continue=1", f"{ADMIN}import/{job.token}/errors.csv"):
            assert other.get(url).status_code == 404
        assert other.post(f"{ADMIN}import/{job.token}/cancel/").status_code == 404
        job.refresh_from_db()
        assert job.next_row == 501

    def test_missing_upload_ends_the_import(self, editor_client):
        rows = [[f"/p{i}", "/t", "301"] for i in range(600)]
        with mock.patch.object(admin_transfer, "SLICE_SECONDS", 0):
            upload(editor_client, csv_upload(rows))
        job = RedirectImport.objects.get()
        imports.delete_stored(job.file_name)
        response = editor_client.post(f"{ADMIN}import/{job.token}/")
        assert b"stored upload is missing" in response.content
        job.refresh_from_db()
        assert job.finished


# --- review follow-ups ----------------------------------------------------------------


def _started(client, rows, **fields):
    """An import started with no time for its first slice, so it waits for Continue."""
    with mock.patch.object(admin_transfer, "SLICE_SECONDS", 0):
        upload(client, csv_upload(rows), **fields)
    return RedirectImport.objects.get()


def test_a_claimed_slice_is_not_run_twice(editor_client):
    from django.utils import timezone

    job = _started(editor_client, [[f"/p{i}", "/t", "301"] for i in range(600)])
    before = Redirect.objects.count()
    RedirectImport.objects.filter(pk=job.pk).update(slice_until=timezone.now() + admin_transfer.SLICE_LEASE)
    assert editor_client.post(f"{ADMIN}import/{job.token}/").status_code == 200
    assert Redirect.objects.count() == before  # another request holds the slice
    RedirectImport.objects.filter(pk=job.pk).update(slice_until=timezone.now() - admin_transfer.SLICE_LEASE)
    editor_client.post(f"{ADMIN}import/{job.token}/")
    job.refresh_from_db()
    assert job.finished and job.slice_until is None and Redirect.objects.count() == 600


def test_an_unexpected_error_ends_the_import(editor_client, caplog):
    job = _started(editor_client, [[f"/p{i}", "/t", "301"] for i in range(600)])
    with mock.patch.object(admin_transfer.Importer, "run", side_effect=RuntimeError("boom")):
        assert editor_client.post(f"{ADMIN}import/{job.token}/").status_code == 200
    job.refresh_from_db()
    assert job.finished and "unexpected error" in job.errors[-1]["message"]
    assert "failed" in caplog.text and stored_files() == []


def test_a_permission_taken_away_stops_the_import(django_user_model):
    from django.contrib.auth.models import Permission

    client = make_client(
        django_user_model, "d", ("view_redirect", "add_redirect", "change_redirect", "delete_redirect")
    )
    job = _started(client, [[f"/p{i}", "/t", "301"] for i in range(600)], mode="replace")
    user = django_user_model.objects.get(username="d")
    user.user_permissions.remove(Permission.objects.get(codename="delete_redirect"))
    assert client.post(f"{ADMIN}import/{job.token}/").status_code == 404


def test_a_file_broken_late_is_refused_at_upload(editor_client):
    body = b'source,target,status\n/a,/b,301\n/c,"/d,301\n/e,/f,301\n'
    response = upload(editor_client, SimpleUploadedFile("rules.csv", body))
    assert response.status_code == 200 and b"cannot be read as CSV" in response.content
    assert not RedirectImport.objects.exists() and stored_files() == []


def test_jsonl_upload(editor_client):
    body = b'{"format": "django-seo-suite", "version": 1, "kind": "redirects"}\n'
    body += b'{"source": "/a", "target": "/b", "status": 301}\n'
    upload(editor_client, SimpleUploadedFile("rules.jsonl", body))
    assert Redirect.objects.get().source == "/a" and stored_files() == []


def test_a_stale_request_does_not_rerun_a_finished_import(editor_client, django_user_model):
    from django.contrib import admin
    from django.test import RequestFactory

    job = _started(editor_client, [[f"/p{i}", "/t", "301"] for i in range(600)])
    stale = RedirectImport.objects.get(pk=job.pk)  # read before the other request finished
    editor_client.post(f"{ADMIN}import/{job.token}/")
    assert RedirectImport.objects.get(pk=job.pk).finished
    request = RequestFactory().post(f"{ADMIN}import/{job.token}/")
    request.user = django_user_model.objects.get(username="editor")
    admin.site._registry[Redirect]._run_slice(request, stale)
    job.refresh_from_db()
    assert job.finished and job.counts["errors"] == 0 and job.counts["created"] == 600


def test_cancel_waits_for_a_running_slice(editor_client):
    from django.utils import timezone

    job = _started(editor_client, [[f"/p{i}", "/t", "301"] for i in range(600)])
    RedirectImport.objects.filter(pk=job.pk).update(slice_until=timezone.now() + admin_transfer.SLICE_LEASE)
    editor_client.post(f"{ADMIN}import/{job.token}/cancel/")
    assert RedirectImport.objects.filter(pk=job.pk).exists()


# --- storage of uploads (REDIRECTS_IMPORT_STORAGE) -----------------------------------------------


@pytest.fixture
def private_storage(settings, tmp_path):
    from django.conf import settings as django_settings

    folder = tmp_path / "private"
    storages = {
        **django_settings.STORAGES,
        "private_imports": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": folder}},
    }
    settings.STORAGES = storages
    settings.SEO_SUITE = {**django_settings.SEO_SUITE, "REDIRECTS_IMPORT_STORAGE": "private_imports"}
    return folder / imports.UPLOAD_DIR


def _files(folder):
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


class TestUploadStorage:
    def test_default_is_django_default_storage(self):
        from django.core.files.storage import default_storage

        assert imports.upload_storage() is default_storage

    def test_alias_keeps_uploads_out_of_the_default_storage(self, editor_client, private_storage):
        rows = [[f"/p{i}", "/t", "301"] for i in range(600)]
        with mock.patch.object(admin_transfer, "SLICE_SECONDS", 0):
            upload(editor_client, csv_upload(rows))
            job = RedirectImport.objects.get()
            assert _files(private_storage) == [f"{job.token}.upload"]
            assert stored_files() == []  # nothing under MEDIA_ROOT
            editor_client.post(f"{ADMIN}import/{job.token}/")  # the next slice reads it back
        job.refresh_from_db()
        assert job.finished and Redirect.objects.count() == 600
        assert _files(private_storage) == []

    def test_orphans_are_removed_from_the_alias(self, private_storage):
        from django.core.files.base import ContentFile

        name = imports.upload_storage().save(f"{imports.UPLOAD_DIR}/orphan.upload", ContentFile(b"x"))
        with mock.patch.object(imports, "ORPHAN_GRACE", imports.ORPHAN_GRACE * 0):
            assert imports.remove_orphan_files() == 1
        assert not imports.upload_storage().exists(name)

    def test_unknown_alias_is_a_form_error_not_a_500(self, editor_client, settings, caplog):
        from django.conf import settings as django_settings

        settings.SEO_SUITE = {**django_settings.SEO_SUITE, "REDIRECTS_IMPORT_STORAGE": "missing"}
        response = upload(editor_client, csv_upload([["/a", "/b", "301"]]))
        assert response.status_code == 200
        assert b"could not be stored" in response.content
        assert not RedirectImport.objects.exists() and not Redirect.objects.exists()
        assert "could not store an uploaded redirect import" in caplog.text


class TestE023:
    def _check(self, settings, value):
        from django.conf import settings as django_settings

        from seo_suite.contrib.redirects.checks import check_import_storage

        settings.SEO_SUITE = {**django_settings.SEO_SUITE, "REDIRECTS_IMPORT_STORAGE": value}
        return [message.id for message in check_import_storage()]

    def test_default(self, settings):
        assert self._check(settings, None) == []

    def test_known_alias(self, settings):
        assert self._check(settings, "default") == []

    @pytest.mark.parametrize("value", ["missing", "", 3, ["default"]])
    def test_unknown_alias(self, settings, value):
        assert self._check(settings, value) == ["seo_suite.E023"]

    def test_registered(self):
        from seo_suite.contrib.redirects.checks import ALL_CHECKS, check_import_storage

        assert check_import_storage in ALL_CHECKS
